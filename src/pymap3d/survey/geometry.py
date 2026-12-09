"""Origin-relative placement geometry for survey observations.

All local conversions are performed on ECEF differences and rotated with the
origin's latitude/longitude directly.  No longitude is subtracted as a bare
number, so an origin at ``-179.999999`` and a marker at ``179.999999`` remain
a fraction of a metre apart instead of being treated as a trip around the
globe.  Exact poles keep the field definition of the local frame: up is the
ellipsoid normal, and east/north follow the origin's declared meridian.
"""

from __future__ import annotations

from math import cos, radians, sin
from typing import Sequence

from ..ecef import ecef2geodetic, geodetic2ecef
from ..ellipsoid import Ellipsoid, resolve_ellipsoid
from ..enu import enu2ecef
from .model import AxisProfile, Attitude, Geodetic


def wrap_longitude(lon: float) -> float:
    """Return a longitude in ``(-180, 180]``."""

    wrapped = (float(lon) + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped == -180.0 else wrapped


def angular_difference(lon1: float, lon2: float) -> float:
    """Signed shortest longitude difference in degrees, in ``(-180, 180]``."""

    return (float(lon1) - float(lon2) + 180.0) % 360.0 - 180.0


def longitude_near(lon: float, reference: float) -> float:
    """Express ``lon`` on the branch closest to ``reference``."""

    lon = wrap_longitude(lon)
    reference = wrap_longitude(reference)
    difference = angular_difference(lon, reference)
    return reference + difference if abs(difference) <= 180.0 else lon


def enu_from_axis_reading(profile: AxisProfile, reading: Sequence[float]) -> tuple[float, float, float]:
    """Convert a device reading in its approved axis order to (east, north, up)."""

    values = (float(reading[0]), float(reading[1]), float(reading[2]))
    enu = [0.0, 0.0, 0.0]
    for (index, sign), value in zip(profile.normalized(), values):
        enu[index] = sign * value
    return enu[0], enu[1], enu[2]


def enu_to_axis_reading(profile: AxisProfile, enu: Sequence[float]) -> tuple[float, float, float]:
    """Express an (east, north, up) vector in the device's approved axis order."""

    e, n, u = (float(enu[0]), float(enu[1]), float(enu[2]))
    return tuple(sign * (e, n, u)[index] for index, sign in profile.normalized())  # type: ignore[return-value]


def enu_to_body_reading(attitude: Attitude, enu: Sequence[float]) -> tuple[float, float, float]:
    """Express an (east, north, up) vector as forward/right/down body values."""

    from ..body import enu2body

    return tuple(
        float(v)
        for v in enu2body(
            float(enu[0]), float(enu[1]), float(enu[2]),
            attitude.yaw, attitude.pitch, attitude.roll,
        )
    )


def body_reading_to_enu(attitude: Attitude, reading: Sequence[float]) -> tuple[float, float, float]:
    """Convert forward/right/down body values into (east, north, up)."""

    from ..body import body2enu

    return tuple(
        float(v)
        for v in body2enu(
            float(reading[0]), float(reading[1]), float(reading[2]),
            attitude.yaw, attitude.pitch, attitude.roll,
        )
    )


def reading_to_enu(
    profile: AxisProfile,
    reading: Sequence[float],
    attitude: Attitude | None = None,
) -> tuple[float, float, float]:
    """Convert a raw reading into ``(east, north, up)``.

    Local profiles (ENU/NED/NWU/SEZ style) are a signed permutation of
    east/north/up.  Body profiles (forward/right/down) additionally need the
    field-approved attitude; a body reading without an approved attitude is
    rejected rather than silently treated as a local reading.
    """

    if profile.kind == "body":
        if attitude is None:
            raise ValueError("body-frame reading requires an approved attitude")
        body = tuple(
            sign * float(reading[index]) for index, sign in profile.normalized()
        )
        return body_reading_to_enu(attitude, body)
    return enu_from_axis_reading(profile, reading)


def enu_at_origin(
    target: Geodetic,
    origin: Geodetic,
    ell: Ellipsoid | None = None,
) -> tuple[float, float, float]:
    """Return ENU offsets of ``target`` from ``origin`` without longitude jumps."""

    ell = resolve_ellipsoid(ell)
    target_lon = wrap_longitude(target.lon)
    origin_lon = wrap_longitude(origin.lon)
    if abs(angular_difference(target_lon, origin_lon)) > 180.0 - 1e-12:
        target_lon += 360.0 if target_lon < origin_lon else -360.0

    x, y, z = geodetic2ecef(target.lat, target_lon, target.h, ell, deg=True)
    x0, y0, z0 = geodetic2ecef(origin.lat, origin_lon, origin.h, ell, deg=True)

    lat0 = radians(origin.lat)
    lon0 = radians(origin_lon)
    u, v, w = x - x0, y - y0, z - z0

    t = cos(lon0) * u + sin(lon0) * v
    east = -sin(lon0) * u + cos(lon0) * v
    up = cos(lat0) * t + sin(lat0) * w
    north = -sin(lat0) * t + cos(lat0) * w

    return float(east), float(north), float(up)


def geodetic_at_offset(
    enu: Sequence[float],
    origin: Geodetic,
    ell: Ellipsoid | None = None,
) -> Geodetic:
    """Return the geodetic position reached by an ENU offset from ``origin``.

    The longitude is unwrapped to stay continuous with the origin so a
    handover does not flip to the other side of the antimeridian.
    """

    ell = resolve_ellipsoid(ell)
    x, y, z = enu2ecef(
        float(enu[0]), float(enu[1]), float(enu[2]),
        origin.lat, origin.lon, origin.h, ell, deg=True,
    )
    lat, lon, h = ecef2geodetic(x, y, z, ell, deg=True)
    lon = longitude_near(float(lon), origin.lon)
    return Geodetic(float(lat), lon, float(h))


def position_distance(left: Geodetic, right: Geodetic, ell: Ellipsoid | None = None) -> float:
    """Three dimensional distance between two geodetic positions, in metres."""

    ell = resolve_ellipsoid(ell)
    x1, y1, z1 = geodetic2ecef(left.lat, left.lon, left.h, ell, deg=True)
    x2, y2, z2 = geodetic2ecef(right.lat, right.lon, right.h, ell, deg=True)
    dx, dy, dz = float(x1 - x2), float(y1 - y2), float(z1 - z2)
    return (dx * dx + dy * dy + dz * dz) ** 0.5


def displaced_position(
    position: Geodetic,
    east: float = 0.0,
    north: float = 0.0,
    up: float = 0.0,
    ell: Ellipsoid | None = None,
) -> Geodetic:
    """Return a position displaced by a local ENU offset at ``position``."""

    return geodetic_at_offset((east, north, up), position, ell)


__all__ = [
    "angular_difference",
    "body_reading_to_enu",
    "displaced_position",
    "enu_at_origin",
    "enu_from_axis_reading",
    "enu_to_axis_reading",
    "enu_to_body_reading",
    "geodetic_at_offset",
    "longitude_near",
    "position_distance",
    "reading_to_enu",
    "wrap_longitude",
]
