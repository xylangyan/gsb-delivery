"""Input model for survey reconciliation.

The model is intentionally plain: every record can be read from a JSON object
and written back to one without losing the original wording.  Physical markers
(``Marker``) are distinct from their handover names (``code``); a base station
code may appear in several generations whose validity intervals must not
overlap for different physical stations.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from math import isfinite
from typing import Any, Iterable, Mapping, Sequence


class SurveyDataError(ValueError):
    """Raised when survey input is malformed or internally inconsistent."""


def _number(value: Any, path: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise SurveyDataError(f"{path}: expected a number, got {value!r}") from exc
    if not isfinite(result):
        raise SurveyDataError(f"{path}: expected a finite number, got {value!r}")
    return result


def _parse_epoch(value: Any, path: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        raise SurveyDataError(f"{path}: expected an ISO date string, got {value!r}")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SurveyDataError(f"{path}: invalid ISO date {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _epoch_text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class Geodetic:
    """A WGS84 (or selected ellipsoid) latitude, longitude and height."""

    lat: float
    lon: float
    h: float

    def __post_init__(self) -> None:
        if not -90.0 <= self.lat <= 90.0:
            raise SurveyDataError(f"latitude out of range: {self.lat}")
        if not isfinite(self.lon):
            raise SurveyDataError(f"longitude is not finite: {self.lon}")

    @classmethod
    def from_value(cls, value: Any, path: str = "position") -> "Geodetic":
        if isinstance(value, Geodetic):
            return value
        if isinstance(value, Mapping):
            lat_keys = ("lat", "latitude")
            lon_keys = ("lon", "lng", "longitude")
            h_keys = ("h", "height", "alt", "altitude")
            try:
                lat = next(value[key] for key in lat_keys if key in value)
                lon = next(value[key] for key in lon_keys if key in value)
                h = next(value[key] for key in h_keys if key in value)
            except StopIteration as exc:
                raise SurveyDataError(
                    f"{path}: expected latitude, longitude and height keys"
                ) from exc
            return cls(
                _number(lat, f"{path}.lat"),
                _number(lon, f"{path}.lon"),
                _number(h, f"{path}.h"),
            )
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 3:
            return cls(
                _number(value[0], f"{path}[0]"),
                _number(value[1], f"{path}[1]"),
                _number(value[2], f"{path}[2]"),
            )
        raise SurveyDataError(f"{path}: unsupported geodetic value {value!r}")

    def to_dict(self) -> dict[str, float]:
        return {"lat": self.lat, "lon": self.lon, "h": self.h}

    def swapped_lon_side(self) -> "Geodetic":
        """Return a copy with the longitude expressed on the opposite branch."""

        lon = self.lon + (360.0 if self.lon < 0 else -360.0)
        return replace(self, lon=lon)


@dataclass(frozen=True)
class Attitude:
    """Field-approved yaw / pitch / roll for an instrument body frame."""

    yaw: float
    pitch: float
    roll: float
    name: str = ""

    @classmethod
    def from_value(cls, value: Any, path: str = "attitude") -> "Attitude":
        if isinstance(value, Attitude):
            return value
        if isinstance(value, Mapping):
            if "name" in value and "yaw" not in value:
                value = value["value"]
            return cls(
                _number(value["yaw"], f"{path}.yaw"),
                _number(value["pitch"], f"{path}.pitch"),
                _number(value["roll"], f"{path}.roll"),
                str(value.get("name", "")),
            )
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 3:
            return cls(
                _number(value[0], f"{path}[0]"),
                _number(value[1], f"{path}[1]"),
                _number(value[2], f"{path}[2]"),
            )
        raise SurveyDataError(f"{path}: unsupported attitude value {value!r}")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"yaw": self.yaw, "pitch": self.pitch, "roll": self.roll}
        if self.name:
            result["name"] = self.name
        return result

    def key(self) -> tuple[float, float, float]:
        return (round(self.yaw, 9), round(self.pitch, 9), round(self.roll, 9))


@dataclass(frozen=True)
class AxisProfile:
    """An approved axis order and sign convention.

    ``kind`` is ``"local"`` for east/north/up style readings or ``"body"`` for
    forward/right/down readings.  A swapped N/E label pair is a different
    profile; it is never treated as equivalent merely because both are local.
    """

    axes: tuple[str, str, str]
    kind: str = "local"
    name: str = ""

    def __post_init__(self) -> None:
        if len(self.axes) != 3:
            raise SurveyDataError("axis profile must contain exactly three labels")
        if self.kind not in {"local", "body"}:
            raise SurveyDataError(f"axis profile kind must be 'local' or 'body', got {self.kind!r}")
        self.normalized()

    @classmethod
    def from_value(cls, value: Any, path: str = "axis_profile") -> "AxisProfile":
        if isinstance(value, AxisProfile):
            return value
        if isinstance(value, str):
            return cls(_labels_from_name(value), name=value)
        if isinstance(value, Mapping):
            axes = value.get("axes")
            if axes is None:
                raise SurveyDataError(f"{path}: missing 'axes'")
            kind = str(value.get("kind", _infer_kind(axes)))
            return cls(tuple(str(x) for x in axes), kind=kind, name=str(value.get("name", "")))
        if isinstance(value, Sequence) and len(value) == 3:
            return cls(tuple(str(x) for x in value), kind=_infer_kind(value))
        raise SurveyDataError(f"{path}: unsupported axis profile {value!r}")

    def normalized(self) -> tuple[tuple[int, int], ...]:
        """Return ``(index, sign)`` pairs into the canonical (x, y, z) vector."""

        return tuple(_axis_label(label, self.kind) for label in self.axes)

    def mapping_key(self) -> tuple[tuple[int, int], ...]:
        return self.normalized()

    def equivalent(self, other: "AxisProfile") -> bool:
        return self.kind == other.kind and self.mapping_key() == other.mapping_key()

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"axes": list(self.axes), "kind": self.kind}
        if self.name:
            result["name"] = self.name
        return result


_LOCAL_LABELS = {
    "e": (0, 1.0),
    "n": (1, 1.0),
    "u": (2, 1.0),
    "w": (0, -1.0),
    "s": (1, -1.0),
    "d": (2, -1.0),
}

_BODY_LABELS = {
    "x": (0, 1.0),
    "y": (1, 1.0),
    "z": (2, 1.0),
}


def _labels_from_name(name: str) -> tuple[str, str, str]:
    normalized = name.lower().replace("/", "").replace("-", "").replace("_", "")
    known = {
        "enu": ("e", "n", "u"),
        "ned": ("n", "e", "d"),
        "nwu": ("n", "w", "u"),
        "sez": ("s", "e", "z"),
        "body": ("x", "y", "z"),
        "xyz": ("x", "y", "z"),
    }
    if normalized in known:
        return known[normalized]
    raise SurveyDataError(f"unknown axis profile name {name!r}")


def _infer_kind(axes: Iterable[Any]) -> str:
    labels = [str(x).lstrip("+-").lower() for x in axes]
    if all(label in _BODY_LABELS for label in labels):
        return "body"
    if all(label in _LOCAL_LABELS for label in labels):
        return "local"
    raise SurveyDataError(f"cannot infer axis kind from labels {axes!r}")


def _axis_label(label: str, kind: str) -> tuple[int, float]:
    text = label.strip().lower()
    sign = 1.0
    if text.startswith("-"):
        sign = -1.0
        text = text[1:]
    elif text.startswith("+"):
        text = text[1:]
    table = _BODY_LABELS if kind == "body" else _LOCAL_LABELS
    if text not in table:
        raise SurveyDataError(
            f"axis label {label!r} is not valid for a {kind} profile "
            f"(valid labels: {', '.join(sorted(table))})"
        )
    index, base_sign = table[text]
    return index, sign * base_sign


def axis_profile_candidates(kind: str) -> list[AxisProfile]:
    """Return every orthogonal signed axis order for a frame kind."""

    from itertools import permutations, product

    labels = tuple("xyz" if kind == "body" else "enu")
    result = []
    for order in permutations(labels):
        for signs in product((1, -1), repeat=3):
            axes = tuple(
                (label if sign > 0 else f"-{label}") for label, sign in zip(order, signs)
            )
            result.append(AxisProfile(axes, kind=kind, name="generated"))
    return result


@dataclass
class StationGeneration:
    """A physical base station and one valid instrument generation."""

    code: str
    id: str
    origin: Geodetic
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    axis_profiles: tuple[AxisProfile, ...] = ()
    attitudes: tuple[Attitude, ...] = ()
    physical_id: str = ""

    def __post_init__(self) -> None:
        if not self.code:
            raise SurveyDataError("station generation requires a station code")
        if not self.id:
            raise SurveyDataError(f"station {self.code}: generation requires an id")
        if self.physical_id == "":
            self.physical_id = self.code
        if self.valid_from and self.valid_to and self.valid_from >= self.valid_to:
            raise SurveyDataError(
                f"station {self.code} generation {self.id}: valid_from must precede valid_to"
            )

    def contains(self, epoch: datetime | None) -> bool:
        if epoch is None:
            return True
        if self.valid_from is not None and epoch < self.valid_from:
            return False
        if self.valid_to is not None and epoch > self.valid_to:
            return False
        return True

    @classmethod
    def from_value(cls, value: Mapping[str, Any], station_code: str, path: str) -> "StationGeneration":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        try:
            origin = Geodetic.from_value(value.get("origin", value.get("local_origin")), f"{path}.origin")
        except SurveyDataError:
            raise
        profiles = tuple(
            AxisProfile.from_value(item, f"{path}.axis_profiles[{i}]")
            for i, item in enumerate(value.get("axis_profiles", ()))
        )
        attitudes = tuple(
            Attitude.from_value(item, f"{path}.attitudes[{i}]")
            for i, item in enumerate(value.get("attitudes", ()))
        )
        return cls(
            code=station_code,
            id=str(value.get("id", value.get("generation", ""))),
            origin=origin,
            valid_from=_parse_epoch(value.get("valid_from"), f"{path}.valid_from"),
            valid_to=_parse_epoch(value.get("valid_to"), f"{path}.valid_to"),
            axis_profiles=profiles,
            attitudes=attitudes,
            physical_id=str(value.get("physical_id", station_code)),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "origin": self.origin.to_dict(),
            "physical_id": self.physical_id,
        }
        if self.valid_from is not None:
            result["valid_from"] = _epoch_text(self.valid_from)
        if self.valid_to is not None:
            result["valid_to"] = _epoch_text(self.valid_to)
        if self.axis_profiles:
            result["axis_profiles"] = [p.to_dict() for p in self.axis_profiles]
        if self.attitudes:
            result["attitudes"] = [a.to_dict() for a in self.attitudes]
        return result


@dataclass
class Station:
    code: str
    generations: list[StationGeneration] = field(default_factory=list)
    physical_id: str = ""

    def __post_init__(self) -> None:
        if not self.code:
            raise SurveyDataError("station requires a code")
        if not self.generations:
            raise SurveyDataError(f"station {self.code}: at least one generation is required")
        self.generations.sort(key=lambda g: g.valid_from or datetime.min.replace(tzinfo=timezone.utc))
        self.physical_id = self.physical_id or self.code
        ids = [g.id for g in self.generations]
        if len(ids) != len(set(ids)):
            raise SurveyDataError(f"station {self.code}: duplicate generation ids")

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str) -> "Station":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        code = str(value.get("code", value.get("id", "")))
        if not code:
            raise SurveyDataError(f"{path}: station requires a code")
        raw_generations = value.get("generations")
        if raw_generations is None:
            raw_generations = [value]
        physical_id = str(value.get("physical_id", code))
        generations = [
            StationGeneration.from_value(item, code, f"{path}.generations[{i}]")
            for i, item in enumerate(raw_generations)
        ]
        for index, item in enumerate(raw_generations):
            if "physical_id" not in item:
                generations[index].physical_id = physical_id
        return cls(code=code, generations=generations, physical_id=physical_id)

    def generation(self, generation_id: str) -> StationGeneration:
        for item in self.generations:
            if item.id == generation_id:
                return item
        raise SurveyDataError(f"station {self.code}: no generation {generation_id!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "physical_id": self.physical_id,
            "generations": [g.to_dict() for g in self.generations],
        }


@dataclass
class Marker:
    """A physical marker and its signed handover name."""

    id: str
    code: str
    signed: Geodetic
    photo: str
    station_code: str
    generation: str = ""
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            raise SurveyDataError("marker requires an id")
        if not self.code:
            raise SurveyDataError(f"marker {self.id}: requires a handover code")
        if self.valid_from and self.valid_to and self.valid_from >= self.valid_to:
            raise SurveyDataError(f"marker {self.id}: valid_from must precede valid_to")

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str) -> "Marker":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        try:
            signed = Geodetic.from_value(
                value.get("signed", value.get("position")), f"{path}.signed"
            )
        except SurveyDataError:
            raise
        return cls(
            id=str(value.get("id", "")),
            code=str(value.get("code", value.get("name", value.get("id", "")))),
            signed=signed,
            photo=str(value.get("photo", value.get("photo_id", ""))),
            station_code=str(value.get("station_code", value.get("station", ""))),
            generation=str(value.get("generation", "")),
            valid_from=_parse_epoch(value.get("valid_from"), f"{path}.valid_from"),
            valid_to=_parse_epoch(value.get("valid_to"), f"{path}.valid_to"),
            note=str(value.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "code": self.code,
            "signed": self.signed.to_dict(),
            "photo": self.photo,
            "station_code": self.station_code,
        }
        if self.generation:
            result["generation"] = self.generation
        if self.valid_from is not None:
            result["valid_from"] = _epoch_text(self.valid_from)
        if self.valid_to is not None:
            result["valid_to"] = _epoch_text(self.valid_to)
        if self.note:
            result["note"] = self.note
        return result


@dataclass
class Observation:
    """One raw observation received from the field.

    ``reading`` is in the order and sign convention of the profile.  The
    profile itself decides whether the reading is local (east/north/up style)
    or body (forward/right/down style); attitudes are applied only to body
    readings, exactly as in the compiled field instrument.
    """

    id: str
    marker_id: str
    station_code: str
    reading: tuple[float, float, float]
    profile: AxisProfile
    residual_limit: float
    attitude: Attitude | None = None
    generation: str = ""
    photo: str = ""
    source: str = ""
    epoch: datetime | None = None
    frame: str = ""
    participates_in_base: bool = True

    def __post_init__(self) -> None:
        if not self.id:
            raise SurveyDataError("observation requires an id")
        if not self.marker_id:
            raise SurveyDataError(f"observation {self.id}: requires a marker id")
        if not self.station_code:
            raise SurveyDataError(f"observation {self.id}: requires a station code")
        if self.residual_limit < 0:
            raise SurveyDataError(f"observation {self.id}: residual_limit must be >= 0")
        if self.frame and self.frame not in {"local", "body"}:
            raise SurveyDataError(
                f"observation {self.id}: frame must be 'local' or 'body', got {self.frame!r}"
            )
        if self.frame and self.frame != self.profile.kind:
            raise SurveyDataError(
                f"observation {self.id}: frame {self.frame!r} does not match "
                f"profile kind {self.profile.kind!r}"
            )

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str) -> "Observation":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        raw_reading = value.get("reading", value.get("observed", value.get("enu")))
        if raw_reading is None:
            raise SurveyDataError(f"{path}: missing reading")
        if not isinstance(raw_reading, Sequence) or isinstance(raw_reading, (str, bytes)):
            raise SurveyDataError(f"{path}.reading: expected a three element sequence")
        if len(raw_reading) != 3:
            raise SurveyDataError(f"{path}.reading: expected exactly three values")
        reading = tuple(_number(x, f"{path}.reading[{i}]") for i, x in enumerate(raw_reading))
        profile_value = value.get(
            "profile",
            value.get("axis_profile", value.get("axes", ("e", "n", "u"))),
        )
        profile = AxisProfile.from_value(profile_value, f"{path}.profile")
        frame = str(value.get("frame", ""))
        if frame and frame != profile.kind:
            raise SurveyDataError(
                f"{path}: frame {frame!r} does not match profile kind {profile.kind!r}"
            )
        attitude_value = value.get("attitude", value.get("attitude_used"))
        attitude = (
            None if attitude_value is None else Attitude.from_value(attitude_value, f"{path}.attitude")
        )
        return cls(
            id=str(value.get("id", "")),
            marker_id=str(value.get("marker", value.get("marker_id", ""))),
            station_code=str(value.get("station_code", value.get("station", ""))),
            reading=reading,
            profile=profile,
            residual_limit=_number(value.get("residual_limit", value.get("limit")), f"{path}.residual_limit"),
            attitude=attitude,
            generation=str(value.get("generation", "")),
            photo=str(value.get("photo", value.get("photo_id", ""))),
            source=str(value.get("source", value.get("file", ""))),
            epoch=_parse_epoch(value.get("epoch", value.get("time")), f"{path}.epoch"),
            frame=frame,
            participates_in_base=bool(value.get("participates_in_base", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "marker": self.marker_id,
            "station_code": self.station_code,
            "reading": list(self.reading),
            "profile": self.profile.to_dict(),
            "residual_limit": self.residual_limit,
        }
        if self.generation:
            result["generation"] = self.generation
        if self.attitude is not None:
            result["attitude"] = self.attitude.to_dict()
        if self.photo:
            result["photo"] = self.photo
        if self.source:
            result["source"] = self.source
        if self.epoch is not None:
            result["epoch"] = _epoch_text(self.epoch)
        if not self.participates_in_base:
            result["participates_in_base"] = False
        return result


@dataclass
class Line:
    id: str
    markers: tuple[str, ...]
    station_code: str = ""
    generation: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            raise SurveyDataError("line requires an id")
        if not self.markers:
            raise SurveyDataError(f"line {self.id}: requires at least one marker")

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str) -> "Line":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        markers = value.get("markers", value.get("points"))
        if markers is None:
            raise SurveyDataError(f"{path}: missing markers")
        return cls(
            id=str(value.get("id", "")),
            markers=tuple(str(x) for x in markers),
            station_code=str(value.get("station_code", value.get("station", ""))),
            generation=str(value.get("generation", "")),
            note=str(value.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"id": self.id, "markers": list(self.markers)}
        if self.station_code:
            result["station_code"] = self.station_code
        if self.generation:
            result["generation"] = self.generation
        if self.note:
            result["note"] = self.note
        return result


@dataclass
class ControlPoint:
    """A field point that must be derivable from the issued handover.

    Control points never participate in the common-attitude or identity
    decision; they are evaluated afterwards against their signed position.
    """

    id: str
    marker_id: str
    observation: Observation
    signed: Geodetic | None = None
    line_id: str = ""
    max_deviation: float = 0.02
    note: str = ""

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str) -> "ControlPoint":
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        if "observation" in value:
            observation = Observation.from_value(value["observation"], f"{path}.observation")
        else:
            observation = Observation.from_value(value, path)
        signed_value = value.get("signed", value.get("position"))
        signed = None if signed_value is None else Geodetic.from_value(signed_value, f"{path}.signed")
        return cls(
            id=str(value.get("id", observation.id)),
            marker_id=str(value.get("marker", observation.marker_id)),
            observation=observation,
            signed=signed,
            line_id=str(value.get("line", value.get("line_id", ""))),
            max_deviation=_number(value.get("max_deviation", 0.02), f"{path}.max_deviation"),
            note=str(value.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        result = self.observation.to_dict()
        result.update({"id": self.id, "marker": self.marker_id})
        if self.signed is not None:
            result["signed"] = self.signed.to_dict()
        if self.line_id:
            result["line"] = self.line_id
        if self.max_deviation != 0.02:
            result["max_deviation"] = self.max_deviation
        return result


@dataclass
class IdentityTicket:
    """A supplemented real-identity slip for one station or marker."""

    id: str
    identity: str
    physical_id: str
    station_code: str = ""
    generation: str = ""
    marker_id: str = ""
    line_id: str = ""
    epoch: datetime | None = None
    source: str = ""
    photo: str = ""

    @classmethod
    def from_value(cls, value: Mapping[str, Any], path: str = "identity_ticket") -> "IdentityTicket":
        if isinstance(value, IdentityTicket):
            return value
        if not isinstance(value, Mapping):
            raise SurveyDataError(f"{path}: expected an object")
        identity = str(value.get("identity", value.get("code", "")))
        physical = str(value.get("physical_id", value.get("physical", "")))
        if not identity or not physical:
            raise SurveyDataError(f"{path}: identity and physical_id are required")
        return cls(
            id=str(value.get("id", "")),
            identity=identity,
            physical_id=physical,
            station_code=str(value.get("station_code", value.get("station", ""))),
            generation=str(value.get("generation", "")),
            marker_id=str(value.get("marker", value.get("marker_id", ""))),
            line_id=str(value.get("line", value.get("line_id", ""))),
            epoch=_parse_epoch(value.get("epoch", value.get("time")), f"{path}.epoch"),
            source=str(value.get("source", "")),
            photo=str(value.get("photo", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "identity": self.identity,
            "physical_id": self.physical_id,
        }
        for key in ("station_code", "generation", "marker_id", "line_id", "source", "photo"):
            value = getattr(self, key)
            if value:
                result[key] = value
        if self.epoch is not None:
            result["epoch"] = _epoch_text(self.epoch)
        return result


@dataclass
class SurveyData:
    """The complete field packet for one reconciliation run."""

    stations: list[Station]
    markers: list[Marker]
    observations: list[Observation]
    lines: list[Line] = field(default_factory=list)
    control_points: list[ControlPoint] = field(default_factory=list)
    ellipsoid: str = "wgs84"
    field_materials: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    station_identity_conflicts: list[tuple[str, str, str, str, str]] = field(
        default_factory=list, init=False, repr=False
    )
    marker_code_conflicts: list[tuple[str, str, str]] = field(
        default_factory=list, init=False, repr=False
    )

    def __post_init__(self) -> None:
        station_codes = [s.code for s in self.stations]
        if len(station_codes) != len(set(station_codes)):
            raise SurveyDataError("duplicate station codes in one packet")
        marker_ids = [m.id for m in self.markers]
        if len(marker_ids) != len(set(marker_ids)):
            raise SurveyDataError("duplicate physical marker ids in one packet")
        observation_ids = [o.id for o in self.observations]
        if len(observation_ids) != len(set(observation_ids)):
            raise SurveyDataError("duplicate observation ids in one packet")
        self._check_station_identities()
        self._check_marker_codes()

    def _check_station_identities(self) -> None:
        self.station_identity_conflicts = []
        for code in {s.code for s in self.stations}:
            station = self.station(code)
            for left_index, left in enumerate(station.generations):
                for right in station.generations[left_index + 1 :]:
                    if left.physical_id == right.physical_id:
                        continue
                    if _intervals_overlap(left, right):
                        self.station_identity_conflicts.append(
                            (code, left.id, right.id, left.physical_id, right.physical_id)
                        )

    def _check_marker_codes(self) -> None:
        self.marker_code_conflicts = []
        for left_index, left in enumerate(self.markers):
            for right in self.markers[left_index + 1 :]:
                if left.code != right.code:
                    continue
                if left.id == right.id:
                    raise SurveyDataError(f"marker id {left.id!r} appears twice")
                if _marker_intervals_overlap(left, right):
                    self.marker_code_conflicts.append((left.code, left.id, right.id))

    def station(self, code: str) -> Station:
        for item in self.stations:
            if item.code == code:
                return item
        raise SurveyDataError(f"unknown station code {code!r}")

    def marker(self, marker_id: str) -> Marker:
        for item in self.markers:
            if item.id == marker_id:
                return item
        raise SurveyDataError(f"unknown marker id {marker_id!r}")

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SurveyData":
        if not isinstance(value, Mapping):
            raise SurveyDataError("survey packet must be a JSON object")
        stations = [
            Station.from_value(item, f"stations[{i}]")
            for i, item in enumerate(value.get("stations", ()))
        ]
        markers = [
            Marker.from_value(item, f"markers[{i}]")
            for i, item in enumerate(value.get("markers", ()))
        ]
        observations = [
            Observation.from_value(item, f"observations[{i}]")
            for i, item in enumerate(value.get("observations", ()))
        ]
        lines = [
            Line.from_value(item, f"lines[{i}]") for i, item in enumerate(value.get("lines", ()))
        ]
        control_points = [
            ControlPoint.from_value(item, f"control_points[{i}]")
            for i, item in enumerate(value.get("control_points", ()))
        ]
        return cls(
            stations=stations,
            markers=markers,
            observations=observations,
            lines=lines,
            control_points=control_points,
            ellipsoid=str(value.get("ellipsoid", "wgs84")),
            field_materials=list(value.get("field_materials", ())),
            metadata=dict(value.get("metadata", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ellipsoid": self.ellipsoid,
            "stations": [s.to_dict() for s in self.stations],
            "markers": [m.to_dict() for m in self.markers],
            "observations": [o.to_dict() for o in self.observations],
        }
        if self.lines:
            result["lines"] = [line.to_dict() for line in self.lines]
        if self.control_points:
            result["control_points"] = [point.to_dict() for point in self.control_points]
        if self.field_materials:
            result["field_materials"] = list(self.field_materials)
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result

    def copy(self) -> "SurveyData":
        return SurveyData.from_dict(json.loads(json.dumps(self.to_dict())))


def _intervals_overlap(left: StationGeneration, right: StationGeneration) -> bool:
    if left.valid_to is not None and right.valid_from is not None and left.valid_to <= right.valid_from:
        return False
    if right.valid_to is not None and left.valid_from is not None and right.valid_to <= left.valid_from:
        return False
    return True


def _marker_intervals_overlap(left: Marker, right: Marker) -> bool:
    if left.valid_to is not None and right.valid_from is not None and left.valid_to <= right.valid_from:
        return False
    if right.valid_to is not None and left.valid_from is not None and right.valid_to <= left.valid_from:
        return False
    return True


def load_survey(path: str | "pathlib.Path") -> SurveyData:
    import pathlib

    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    return SurveyData.from_dict(data)


def dump_survey(data: SurveyData, path: str | "pathlib.Path") -> None:
    import pathlib

    pathlib.Path(path).write_text(
        json.dumps(data.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


__all__ = [
    "Attitude",
    "AxisProfile",
    "ControlPoint",
    "Geodetic",
    "IdentityTicket",
    "Line",
    "Marker",
    "Observation",
    "Station",
    "StationGeneration",
    "SurveyData",
    "SurveyDataError",
    "axis_profile_candidates",
    "dump_survey",
    "load_survey",
]
