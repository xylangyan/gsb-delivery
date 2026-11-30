"""Intake-order driven triangulation for CityJSON surfaces.

An intake order selects faces by their original position
``(CityObject id, geometry index, shell index, face index)`` and gives straight
seam segments that cut those faces.  Only the solid part of a face is
triangulated: seam pieces that cross a hole are ignored.

New points that a seam creates on an outer edge are propagated to the faces
that topologically share that edge in the same LoD (the same edge with reversed
winding).  Faces that only have a vertex with the same coordinates, but do not
share the edge, are left alone.

Triangles inherit the semantics, materials and texture coordinates of their
source face.  Texture coordinates at a new point are interpolated along the
source edge, so a corner can be traced back to an original corner or to an
original edge of its own face.

The progress of an intake is stored under the top-level ``+intake`` member of
the output.  Ordinary CityJSON readers ignore that member.  Reopening the
output keeps completed faces, keeps locked faces in their pre-intake state and
records the edge that must be unlocked before a pending face is submitted
again.
"""

import copy
import json
import math

from cjio import errors

INTAKE_MEMBER = "+intake"
EPS = 1e-8
TOL = 1e-7


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _round_point(point):
    return tuple(round(float(value), 9) + 0.0 for value in point)


def _same(a, b, tol=TOL):
    if len(a) != len(b):
        return False
    return all(abs(float(a[i]) - float(b[i])) <= tol for i in range(len(a)))


def _same2(a, b, tol=TOL):
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _ring_area(ring):
    total = 0.0
    for index, point in enumerate(ring):
        nxt = ring[(index + 1) % len(ring)]
        total += point[0] * nxt[1] - nxt[0] * point[1]
    return total * 0.5


def _point_in_ring(point, ring):
    x, y = point[0], point[1]
    inside = False
    for index, a in enumerate(ring):
        b = ring[(index + 1) % len(ring)]
        if (a[1] > y) != (b[1] > y):
            xin = (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]
            if x < xin:
                inside = not inside
    return inside


def _within_box(point, a, b, tol=TOL):
    return (
        min(a[0], b[0]) - tol <= point[0] <= max(a[0], b[0]) + tol
        and min(a[1], b[1]) - tol <= point[1] <= max(a[1], b[1]) + tol
    )


def _on_segment(point, a, b, tol=TOL):
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= tol:
        return False
    cross = dx * (point[1] - a[1]) - dy * (point[0] - a[0])
    if abs(cross) > tol * max(length, 1.0):
        return False
    return _within_box(point, a, b, tol)


def _segment_intersection(a, b, c, d):
    ax, ay = a[0], a[1]
    bx, by = b[0], b[1]
    cx, cy = c[0], c[1]
    dx, dy = d[0], d[1]
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denominator = rx * sy - ry * sx
    if abs(denominator) < 1e-14:
        return None
    qx, qy = cx - ax, cy - ay
    t = (qx * sy - qy * sx) / denominator
    u = (qx * ry - qy * rx) / denominator
    if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= u <= 1 + 1e-9:
        return (t, u)
    return None


def _proper_cross(a, b, c, d):
    if _same2(a, c) or _same2(a, d) or _same2(b, c) or _same2(b, d):
        return False
    hit = _segment_intersection(a, b, c, d)
    if hit is None:
        return False
    return 1e-9 < hit[0] < 1 - 1e-9 and 1e-9 < hit[1] < 1 - 1e-9


def _interpolate(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _length(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _parameter_on(a, b, point):
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    if abs(dx) >= abs(dy):
        return (point[0] - a[0]) / dx if dx != 0.0 else 0.0
    return (point[1] - a[1]) / dy if dy != 0.0 else 0.0


def _dedupe(points):
    result = []
    for point in points:
        if not any(_same2(point, other) for other in result):
            result.append(point)
    return result


def _distinct_ring(ring):
    result = []
    for point in ring:
        if not result or not _same2(result[-1], point):
            result.append(point)
    if len(result) > 1 and _same2(result[0], result[-1]):
        result.pop()
    return result


_FACE_NAMES = {
    "object": (
        "object",
        "object_id",
        "cityobject",
        "city_object",
        "id",
        "co",
        "coid",
        "cityobject_id",
    ),
    "geometry": ("geometry", "geometry_index", "geom", "geom_index", "g"),
    "shell": ("shell", "shell_index", "shellindex", "s"),
    "face": ("face", "face_index", "faceindex", "index", "f", "position"),
}


def _pick(mapping, names):
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


def face_key(reference):
    """Normalise a face reference to ``(object, geometry, shell, face)``.

    ``shell`` is ``None`` for MultiSurface/CompositeSurface geometries.
    """
    if isinstance(reference, (list, tuple)):
        if len(reference) == 3:
            object_id, geometry, face = reference
            return (str(object_id), int(geometry), None, int(face))
        if len(reference) >= 4:
            object_id, geometry, shell, face = reference[:4]
            shell = None if shell in (None, "", "-") else int(shell)
            return (str(object_id), int(geometry), shell, int(face))
        raise ValueError("A face reference needs 3 or 4 values")
    if isinstance(reference, str):
        parts = reference.split(":")
        if len(parts) == 3:
            return (parts[0], int(parts[1]), None, int(parts[2]))
        if len(parts) == 4:
            shell = None if parts[2] in ("", "-", "None", "null") else int(parts[2])
            return (parts[0], int(parts[1]), shell, int(parts[3]))
        raise ValueError("Cannot parse face reference: %s" % reference)
    if not isinstance(reference, dict):
        raise ValueError("Invalid face reference: %r" % (reference,))
    object_id = _pick(reference, _FACE_NAMES["object"])
    geometry = _pick(reference, _FACE_NAMES["geometry"])
    shell = _pick(reference, _FACE_NAMES["shell"])
    face = _pick(reference, _FACE_NAMES["face"])
    if object_id is None or geometry is None or face is None:
        raise ValueError("A face reference needs object, geometry, shell and face")
    if isinstance(shell, str) and shell in ("", "-", "None", "null"):
        shell = None
    return (
        str(object_id),
        int(geometry),
        None if shell is None else int(shell),
        int(face),
    )


def key_to_string(key):
    return "|".join("" if part is None else str(part) for part in key)


def string_to_key(text):
    parts = text.split("|")
    if len(parts) != 4:
        raise ValueError("Invalid face key: %s" % text)
    return (
        parts[0],
        int(parts[1]),
        None if parts[2] == "" else int(parts[2]),
        int(parts[3]),
    )


def _point3(value):
    if isinstance(value, dict):
        for name in ("point", "vertex", "coordinate", "coordinates", "xyz"):
            if name in value:
                return _point3(value[name])
        raise ValueError("Invalid point: %r" % (value,))
    if isinstance(value, (list, tuple)):
        if len(value) == 2:
            return (float(value[0]), float(value[1]), 0.0)
        if len(value) >= 3:
            return (float(value[0]), float(value[1]), float(value[2]))
    raise ValueError("Invalid point: %r" % (value,))


def _segment(value):
    if isinstance(value, dict):
        for name in ("segment", "seam", "cut", "line", "points"):
            if name in value:
                return _segment(value[name])
        raise ValueError("Invalid seam: %r" % (value,))
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (_point3(value[0]), _point3(value[1]))
    raise ValueError("Invalid seam: %r" % (value,))


def _entry_seams(entry):
    seams = []
    for name in ("seams", "cuts", "segments", "lines", "seam_lines", "slits"):
        if name in entry:
            value = entry[name]
            if isinstance(value, dict):
                value = [value]
            for item in value:
                seams.append(_segment(item))
    for name in ("seam", "cut", "segment"):
        if name in entry:
            seams.append(_segment(entry[name]))
    return seams


class IntakeOrder:
    """A parsed intake order."""

    def __init__(self, data, lod=None):
        if isinstance(data, IntakeOrder):
            self.__dict__ = copy.deepcopy(data.__dict__)
            return
        if isinstance(data, str):
            text = data.strip()
            if not text:
                raise ValueError("The intake order is empty")
            if text[0] in "{[":
                data = json.loads(text)
            else:
                with open(data, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("The intake order must be a JSON object")
        lod = lod if lod is not None else data.get("lod")
        self.lod = None if lod in (None, "", "None") else str(lod)
        if self.lod is None:
            raise ValueError("The intake order requires an LoD")
        self.faces = []
        self.seams = []
        self.extra = {}

        raw_faces = data.get("faces", data.get("surfaces", []))
        if isinstance(raw_faces, dict):
            converted = []
            for name, value in raw_faces.items():
                item = dict(value) if isinstance(value, dict) else {"object": value}
                item.setdefault("object", name)
                converted.append(item)
            raw_faces = converted
        for item in raw_faces:
            if not isinstance(item, dict):
                self.faces.append({"key": face_key(item), "seams": []})
            else:
                status = item.get("status")
                locked = bool(
                    item.get("locked", item.get("is_locked", False))
                )
                if isinstance(status, str) and status.lower() in (
                    "locked",
                    "lock",
                    "ingested",
                    "delivered",
                    "done",
                    "accepted",
                ):
                    locked = True
                for flag in ("ingested", "delivered", "accepted"):
                    if item.get(flag) is True:
                        locked = True
                self.faces.append(
                    {
                        "key": face_key(item),
                        "seams": _entry_seams(item),
                        "locked": locked,
                        "status": status,
                        "material": item.get("material"),
                    }
                )

        raw_seams = data.get(
            "seams", data.get("cuts", data.get("segments", []))
        )
        if isinstance(raw_seams, dict):
            raw_seams = [raw_seams]
        for item in raw_seams:
            if not isinstance(item, dict):
                self.seams.append({"face": None, "segment": _segment(item)})
                continue
            reference = None
            for name in ("face", "faces", "source", "target"):
                if name in item:
                    reference = item[name]
                    break
            segment = _segment(item)
            if reference is None:
                self.seams.append({"face": None, "segment": segment})
                continue
            references = reference if isinstance(reference, list) else [reference]
            for one in references:
                self.seams.append({"face": face_key(one), "segment": segment})

        locked_value = None
        for name in ("locked", "lock", "ingested", "delivered", "accepted"):
            if name in data:
                locked_value = data[name]
                break
        self.locked = self._references(locked_value)
        unlock_value = None
        for name in ("unlock", "unlocked", "release"):
            if name in data:
                unlock_value = data[name]
                break
        self.unlock = self._references(unlock_value)
        for name in ("version", "metadata", "note", "description", "name"):
            if name in data:
                self.extra[name] = data[name]

    @staticmethod
    def _references(value):
        if value is None:
            return []
        if isinstance(value, (dict, str)):
            return [face_key(value)]
        if (
            isinstance(value, (list, tuple))
            and len(value) in (3, 4)
            and not isinstance(value[0], (dict, list, tuple))
        ):
            return [face_key(value)]
        return [face_key(item) for item in value]

    def seams_for(self, key):
        return [
            item["segment"]
            for item in self.seams
            if item["face"] is None or item["face"] == key
        ]


def geometry_shells(geometry):
    geometry_type = geometry.get("type")
    if geometry_type in ("MultiSurface", "CompositeSurface"):
        return [(None, geometry["boundaries"])]
    if geometry_type == "Solid":
        return list(enumerate(geometry["boundaries"]))
    if geometry_type in ("MultiSolid", "CompositeSolid"):
        raise ValueError(
            "MultiSolid/CompositeSolid is not supported by the intake; use Solid"
        )
    raise ValueError("Unsupported geometry type: %s" % geometry_type)


def _values_for_shell(container, shell_index):
    values = container.get("values")
    if values is None:
        return None
    if shell_index is None:
        return values
    if not isinstance(values, list):
        return None
    if len(values) == 1:
        inner = values[0]
        if isinstance(inner, list) and (
            not inner
            or not isinstance(inner[0], list)
            or len(inner) <= shell_index
        ):
            return inner
    if shell_index < len(values):
        return values[shell_index]
    return None


def _face_value(container, shell_index, face_index):
    values = _values_for_shell(container, shell_index)
    if values is None or face_index >= len(values):
        return None
    return values[face_index]


def _semantics_index(geometry, shell_index, face_index):
    semantics = geometry.get("semantics")
    if semantics is None:
        return None
    return _face_value(semantics, shell_index, face_index)


def _material_value(geometry, shell_index, face_index, name):
    material = geometry.get("material", {}).get(name)
    if material is None:
        return None
    if "value" in material:
        return material["value"]
    return _face_value(material, shell_index, face_index)


def _texture_record(geometry, shell_index, face_index, name):
    texture = geometry.get("texture", {}).get(name)
    if texture is None:
        return None
    if "value" in texture:
        return texture["value"]
    return _face_value(texture, shell_index, face_index)


class FaceProjection:
    def __init__(self, ring3d):
        unique = []
        for point in ring3d:
            if not any(_same(point, other, 1e-9) for other in unique):
                unique.append(point)
        count = len(unique) or 1
        self.origin = (
            sum(point[0] for point in unique) / count,
            sum(point[1] for point in unique) / count,
            sum(point[2] for point in unique) / count,
        )
        self.normal = self._newell(ring3d)
        self.axis_u, self.axis_v = self._basis(self.normal)

    @staticmethod
    def _newell(ring):
        normal = [0.0, 0.0, 0.0]
        for index, point in enumerate(ring):
            nxt = ring[(index + 1) % len(ring)]
            normal[0] += (point[1] - nxt[1]) * (point[2] + nxt[2])
            normal[1] += (point[2] - nxt[2]) * (point[0] + nxt[0])
            normal[2] += (point[0] - nxt[0]) * (point[1] + nxt[1])
        length = math.sqrt(sum(value * value for value in normal))
        if length < 1e-14:
            return (0.0, 0.0, 1.0)
        return tuple(value / length for value in normal)

    @staticmethod
    def _basis(normal):
        helper = (1.0, 0.0, 0.0) if abs(normal[0]) < 0.9 else (0.0, 1.0, 0.0)
        u = (
            helper[1] * normal[2] - helper[2] * normal[1],
            helper[2] * normal[0] - helper[0] * normal[2],
            helper[0] * normal[1] - helper[1] * normal[0],
        )
        length = math.sqrt(sum(value * value for value in u))
        u = tuple(value / length for value in u)
        v = (
            normal[1] * u[2] - normal[2] * u[1],
            normal[2] * u[0] - normal[0] * u[2],
            normal[0] * u[1] - normal[1] * u[0],
        )
        return u, v

    def project(self, point):
        dx = point[0] - self.origin[0]
        dy = point[1] - self.origin[1]
        dz = point[2] - self.origin[2]
        return (
            dx * self.axis_u[0] + dy * self.axis_u[1] + dz * self.axis_u[2],
            dx * self.axis_v[0] + dy * self.axis_v[1] + dz * self.axis_v[2],
        )

    def unproject(self, point2):
        return (
            self.origin[0]
            + point2[0] * self.axis_u[0]
            + point2[1] * self.axis_v[0],
            self.origin[1]
            + point2[0] * self.axis_u[1]
            + point2[1] * self.axis_v[1],
            self.origin[2]
            + point2[0] * self.axis_u[2]
            + point2[1] * self.axis_v[2],
        )


def _planar_cycles(rings, seams):
    coordinate_to_id = {}
    vertices = []

    def vertex_id(point):
        key = (round(point[0], 9), round(point[1], 9))
        if key not in coordinate_to_id:
            coordinate_to_id[key] = len(vertices)
            vertices.append(key)
        return coordinate_to_id[key]

    edges = set()
    for ring in rings:
        ids = [vertex_id(point) for point in ring]
        for index, current in enumerate(ids):
            nxt = ids[(index + 1) % len(ids)]
            if current != nxt:
                edges.add((min(current, nxt), max(current, nxt)))
    for a, b in seams:
        current, nxt = vertex_id(a), vertex_id(b)
        if current != nxt:
            edges.add((min(current, nxt), max(current, nxt)))

    adjacency = {index: set() for index in range(len(vertices))}
    for a, b in edges:
        adjacency[a].add(b)
        adjacency[b].add(a)
    ordered = {
        index: sorted(
            neighbours,
            key=lambda n: math.atan2(
                vertices[n][1] - vertices[index][1],
                vertices[n][0] - vertices[index][0],
            ),
        )
        for index, neighbours in adjacency.items()
    }

    used = set()
    cycles = []
    for a in ordered:
        for b in ordered[a]:
            if (a, b) in used:
                continue
            cycle = []
            current, nxt = a, b
            while (current, nxt) not in used:
                used.add((current, nxt))
                cycle.append(current)
                around = ordered[nxt]
                position = around.index(current)
                current, nxt = nxt, around[(position - 1) % len(around)]
            cycles.append(cycle)
    return vertices, cycles


def _sample_point(cycle, vertices):
    points = [vertices[index] for index in cycle]
    if len(points) >= 3:
        candidate = (
            sum(point[0] for point in points) / len(points),
            sum(point[1] for point in points) / len(points),
        )
        if _point_in_ring(candidate, points):
            return candidate
    for index in range(len(points)):
        midpoint = _interpolate(points[index], points[(index + 1) % len(points)], 0.5)
        for shift in ((1e-6, 1e-6), (-1e-6, 1e-6), (1e-6, -1e-6), (-1e-6, -1e-6)):
            candidate = (midpoint[0] + shift[0], midpoint[1] + shift[1])
            if _point_in_ring(candidate, points):
                return candidate
    return points[0]


def _ear_clip(points):
    ring = list(points)
    if len(ring) < 3:
        return None
    if _ring_area(ring) < 0:
        ring.reverse()
    indices = list(range(len(ring)))
    triangles = []
    guard = 0
    while len(indices) > 3 and guard < 10000:
        guard += 1
        found = False
        for position in range(len(indices)):
            i0 = indices[position - 1]
            i1 = indices[position]
            i2 = indices[(position + 1) % len(indices)]
            a, b, c = ring[i0], ring[i1], ring[i2]
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (
                c[0] - a[0]
            )
            if cross <= EPS:
                continue
            blocked = False
            for other in indices:
                if other in (i0, i1, i2):
                    continue
                point = ring[other]
                if point == a or point == b or point == c:
                    continue
                d1 = (b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (
                    point[0] - a[0]
                )
                d2 = (c[0] - b[0]) * (point[1] - b[1]) - (c[1] - b[1]) * (
                    point[0] - b[0]
                )
                d3 = (a[0] - c[0]) * (point[1] - c[1]) - (a[1] - c[1]) * (
                    point[0] - c[0]
                )
                if d1 >= -EPS and d2 >= -EPS and d3 >= -EPS:
                    blocked = True
                    break
            if blocked:
                continue
            triangles.append((ring[i0], ring[i1], ring[i2]))
            indices.pop(position)
            found = True
            break
        if not found:
            return None
    if len(indices) == 3:
        triangles.append((ring[indices[0]], ring[indices[1]], ring[indices[2]]))
    return triangles


def _visible(a, b, rings):
    if _length(a, b) <= TOL:
        return False
    midpoint = _interpolate(a, b, 0.5)
    if not _point_in_ring(midpoint, rings[0]):
        return False
    for hole in rings[1:]:
        if _point_in_ring(midpoint, hole):
            return False
    for ring in rings:
        for index, c in enumerate(ring):
            d = ring[(index + 1) % len(ring)]
            if _proper_cross(a, b, c, d):
                return False
    return True


def _bridge_and_clip(outer, holes):
    rings = [outer] + list(holes)
    if not holes:
        return _ear_clip(outer)
    sequence = list(outer)
    pending = list(holes)
    while pending:
        best = None
        chosen = None
        bridge = None
        for hole in pending:
            for outer_index, a in enumerate(sequence):
                for hole_index, point in enumerate(hole):
                    if not _visible(a, point, rings):
                        continue
                    score = _length(a, point)
                    if best is None or score < best:
                        best = score
                        chosen = hole
                        bridge = (outer_index, hole_index)
        if chosen is None:
            return None
        outer_index, hole_index = bridge
        tail = chosen[hole_index:] + chosen[:hole_index]
        sequence = (
            sequence[: outer_index + 1]
            + tail
            + [tail[0]]
            + sequence[outer_index + 1 :]
        )
        pending.remove(chosen)
    return _ear_clip(sequence)


def _clip_seam(a, b, rings):
    params = [0.0, 1.0]
    for ring in rings:
        for index, c in enumerate(ring):
            d = ring[(index + 1) % len(ring)]
            hit = _segment_intersection(a, b, c, d)
            if hit is not None:
                params.append(hit[0])
    for point in [point for ring in rings for point in ring]:
        if _on_segment(point, a, b):
            params.append(_parameter_on(a, b, point))
    params = sorted({round(value, 9) for value in params})
    cuts = [_interpolate(a, b, value) for value in params]
    result = []
    for index in range(len(cuts) - 1):
        start, end = cuts[index], cuts[index + 1]
        if _length(start, end) <= TOL:
            continue
        midpoint = _interpolate(start, end, 0.5)
        if not _point_in_ring(midpoint, rings[0]):
            continue
        if any(_point_in_ring(midpoint, hole) for hole in rings[1:]):
            continue
        result.append((start, end))
    return result


def _splice_ring(ring, points):
    ring = _distinct_ring(ring)
    closed = ring + [ring[0]]
    result = [ring[0]]
    for index in range(len(closed) - 1):
        a, b = closed[index], closed[index + 1]
        inside = []
        for point in points:
            if _same2(point, a) or _same2(point, b):
                continue
            if _on_segment(point, a, b):
                inside.append((_parameter_on(a, b, point), point))
        inside.sort(key=lambda item: item[0])
        for _, point in inside:
            if not _same2(result[-1], point):
                result.append(point)
        if not _same2(result[-1], b):
            result.append(b)
    return _distinct_ring(result)


def _cut_polygon(rings, seams, extra_points=()):
    outer = _distinct_ring(rings[0])
    holes = [_distinct_ring(ring) for ring in rings[1:]]
    if _ring_area(outer) < 0:
        outer.reverse()
    holes = [list(reversed(hole)) if _ring_area(hole) > 0 else hole for hole in holes]
    local = [outer] + holes

    clipped = []
    for a, b in seams:
        clipped.extend(_clip_seam(a, b, local))

    all_points = _dedupe(
        [point for ring in local for point in ring]
        + [point for segment in clipped for point in segment]
        + list(extra_points)
    )
    local = [_splice_ring(ring, all_points) for ring in local]
    outer, holes = local[0], local[1:]

    if not clipped:
        if extra_points:
            constraints = _boundary_constraints(outer, holes, extra_points)
            if constraints:
                clipped = constraints
        if not clipped:
            triangles = _bridge_and_clip(outer, holes)
            if triangles is None:
                raise ValueError("could not triangulate the face")
            return triangles

    if extra_points:
        trial = _ear_clip_trial(local, clipped)
        for point in extra_points:
            if any(_same(point, corner, 1e-6) for triangle in trial for corner in triangle):
                continue
            constraints = _boundary_constraints(outer, holes, [point])
            if constraints:
                clipped = clipped + constraints
                trial = _ear_clip_trial(local, clipped)

    vertices, cycles = _planar_cycles(local, clipped)
    triangles = []
    for cycle in cycles:
        polygon = [vertices[index] for index in cycle]
        area = _ring_area(polygon)
        if area <= EPS:
            continue
        sample = _sample_point(cycle, vertices)
        if not _point_in_ring(sample, outer):
            continue
        if any(_point_in_ring(sample, hole) for hole in holes):
            continue
        piece = _ear_clip(polygon)
        if piece is None:
            raise ValueError("could not triangulate a cut piece")
        triangles.extend(piece)
    if not triangles:
        raise ValueError("the seam leaves no solid part")
    return triangles


def _ear_clip_trial(rings, seams):
    try:
        vertices, cycles = _planar_cycles(rings, seams)
    except Exception:
        return []
    outer = rings[0]
    holes = rings[1:]
    triangles = []
    for cycle in cycles:
        polygon = [vertices[index] for index in cycle]
        if _ring_area(polygon) <= EPS:
            continue
        sample = _sample_point(cycle, vertices)
        if not _point_in_ring(sample, outer):
            continue
        if any(_point_in_ring(sample, hole) for hole in holes):
            continue
        piece = _ear_clip(polygon)
        if piece is None:
            return []
        triangles.extend(piece)
    return triangles


def _boundary_constraints(outer, holes, extra_points):
    rings = [outer] + list(holes)
    constraints = []
    for point in extra_points:
        on_boundary = False
        for ring in rings:
            for index, a in enumerate(ring):
                b = ring[(index + 1) % len(ring)]
                if _same2(point, a) or _same2(point, b) or _on_segment(point, a, b):
                    on_boundary = True
                    break
            if on_boundary:
                break
        if not on_boundary:
            continue
        candidates = []
        for ring in rings:
            for vertex in ring:
                if _same2(vertex, point):
                    continue
                if _visible(point, vertex, rings):
                    candidates.append(vertex)
        if not candidates:
            continue
        target = min(candidates, key=lambda vertex: _length(point, vertex))
        constraints.append((point, target))
    return constraints


def _looks_like_uv(value):
    """A CityJSON texture coordinate is a pair of numbers."""
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and _is_number(value[0])
        and _is_number(value[1])
    )


def _looks_like_ring_record(value):
    """A ring record is ``[texture_index, uv, ...]`` or a bare UV list."""
    if not isinstance(value, list) or not value:
        return False
    first = value[0]
    if first is None or _is_number(first):
        return True
    return _looks_like_uv(first)


def _unwrap_ring(item):
    while (
        isinstance(item, list)
        and len(item) == 1
        and isinstance(item[0], list)
        and _looks_like_ring_record(item[0])
    ):
        item = item[0]
    return item


def _normalise_texture_record(record, ring_count):
    """Return one ring record per ring of the face.

    CityJSON stores ``values[face][ring]`` as ``[texture_index, uv, ...]``.
    Producers often wrap a ring record in an extra list; both forms are
    accepted, as are explicit ``[u, v]`` pairs.
    """
    if record is None or not isinstance(record, list) or not record:
        return [None] * ring_count
    if len(record) == 1 and record[0] is None:
        return [None] * ring_count
    if ring_count == 1:
        return [_unwrap_ring(record)]
    if len(record) == ring_count:
        items = [_unwrap_ring(item) for item in record]
        if all(_looks_like_ring_record(item) or item is None for item in items):
            return items
    if len(record) == 1:
        inner = record[0]
        if isinstance(inner, list) and len(inner) == ring_count:
            items = [_unwrap_ring(item) for item in inner]
            if all(_looks_like_ring_record(item) or item is None for item in items):
                return items
    return [_unwrap_ring(record)] + [None] * (ring_count - 1)


class TextureRing:
    def __init__(self, record, ring, vertices_texture):
        self.texture_index = None
        self.has_index = False
        self.valid = False
        self.uvs = {}
        if record is None or not isinstance(record, list) or not record:
            return
        items = list(record)
        if items[0] is None:
            return
        if _is_number(items[0]):
            self.has_index = True
            self.texture_index = int(items[0])
            items = items[1:]
        if len(items) != len(ring):
            return
        resolved = []
        for item in items:
            if item is None:
                resolved.append(None)
            elif _is_number(item):
                self.has_index = True
                if vertices_texture is None or int(item) >= len(vertices_texture):
                    resolved.append(None)
                else:
                    pair = vertices_texture[int(item)]
                    resolved.append(
                        (float(pair[0]), float(pair[1])) if len(pair) >= 2 else None
                    )
            elif _looks_like_uv(item):
                resolved.append((float(item[0]), float(item[1])))
            else:
                resolved.append(None)
        if all(value is None for value in resolved):
            return
        for point, uv in zip(ring, resolved):
            if uv is not None:
                self.uvs[_round_point(point)] = uv
        self.valid = True


class TextureField:
    def __init__(self, record, rings, vertices_texture):
        self.rings = [
            TextureRing(part, ring, vertices_texture)
            for part, ring in zip(
                _normalise_texture_record(record, len(rings)), rings
            )
        ]
        outer = self.rings[0] if self.rings else None
        self.valid = bool(outer and outer.valid)
        self.has_index = bool(outer and outer.has_index)
        self.texture_index = outer.texture_index if outer else None


def _uv_for_point(point, rings, field):
    if field is None or not field.valid:
        return None, None
    for ring_index, ring in enumerate(rings):
        uvs = field.rings[ring_index].uvs if ring_index < len(field.rings) else {}
        key = _round_point(point)
        if key in uvs:
            return uvs[key], {"kind": "vertex", "point": list(key)}
        for index, a in enumerate(ring):
            b = ring[(index + 1) % len(ring)]
            if not _on_segment(point, a, b):
                continue
            ka = _round_point(a)
            kb = _round_point(b)
            if ka in uvs and kb in uvs:
                t = _parameter_on(a, b, point)
                ua, ub = uvs[ka], uvs[kb]
                uv = (ua[0] + (ub[0] - ua[0]) * t, ua[1] + (ub[1] - ua[1]) * t)
                return uv, {
                    "kind": "edge",
                    "t": t,
                    "edge": [list(ka), list(kb)],
                    "from": [list(ua), list(ub)],
                }
    return None, None


class VertexGrid:
    def __init__(self, j):
        self.j = j
        if "transform" in j:
            self.scale = [float(value) for value in j["transform"]["scale"]]
            self.translate = [float(value) for value in j["transform"]["translate"]]
        else:
            self.scale = [1.0, 1.0, 1.0]
            self.translate = [0.0, 0.0, 0.0]
        self.index_by_key = {}
        for index, vertex in enumerate(j.get("vertices", [])):
            key = tuple(int(round(float(value))) for value in vertex)
            self.index_by_key.setdefault(key, index)

    def key(self, point):
        return tuple(
            int(
                round(
                    (float(point[axis]) - self.translate[axis]) / self.scale[axis]
                )
            )
            for axis in range(3)
        )

    def real(self, key):
        return tuple(
            key[axis] * self.scale[axis] + self.translate[axis] for axis in range(3)
        )

    def _check_grid(self, point, key):
        real = self.real(key)
        deviation = max(
            abs(float(point[axis]) - real[axis]) for axis in range(3)
        )
        if deviation > 1e-6:
            raise errors.CJInvalidOperation(
                "Point %r cannot be represented on the coordinate grid"
                % (tuple(point),)
            )
        return real

    def index(self, point):
        key = self.key(point)
        self._check_grid(point, key)
        if key not in self.index_by_key:
            self.index_by_key[key] = len(self.j["vertices"])
            self.j["vertices"].append(list(key))
        return self.index_by_key[key]

    def canonical(self, point):
        key = self.key(point)
        if key in self.index_by_key:
            return self.real(key)
        return self._check_grid(point, key)


class UVStore:
    def __init__(self, j):
        self.j = j
        if "appearance" not in j:
            j["appearance"] = {}
        self.vertices_texture = j["appearance"].get("vertices-texture")
        if self.vertices_texture is None:
            self.vertices_texture = []
        self.lookup = {}
        for index, uv in enumerate(self.vertices_texture):
            if isinstance(uv, list) and len(uv) >= 2:
                self.lookup.setdefault(
                    (round(float(uv[0]), 9), round(float(uv[1]), 9)), index
                )

    def index(self, uv):
        key = (round(float(uv[0]), 9), round(float(uv[1]), 9))
        if key not in self.lookup:
            self.lookup[key] = len(self.vertices_texture)
            self.vertices_texture.append([float(uv[0]), float(uv[1])])
        return self.lookup[key]

    def commit(self):
        if self.vertices_texture:
            self.j["appearance"]["vertices-texture"] = self.vertices_texture


def _state(j):
    state = j.setdefault(INTAKE_MEMBER, {})
    state.setdefault("version", 1)
    state.setdefault("lod", None)
    state.setdefault("geometries", {})
    state.setdefault("faces", {})
    state.setdefault("pending", {})
    state.setdefault("triangles", {})
    state.setdefault("deliveries", 0)
    return state


def _geometry_text(object_id, geometry_index):
    return object_id + "|" + str(geometry_index)


def _ensure_geometry(j, state, object_id, geometry_index, grid):
    text = _geometry_text(object_id, geometry_index)
    if text in state["geometries"]:
        return state["geometries"][text]
    geometry = j["CityObjects"][object_id]["geometry"][geometry_index]
    if geometry.get("type") not in (
        "MultiSurface",
        "CompositeSurface",
        "Solid",
    ):
        return None
    entry = {
        "object": object_id,
        "geometry": geometry_index,
        "type": geometry.get("type"),
        "lod": geometry.get("lod"),
        "shells": [],
    }
    for shell_index, faces in geometry_shells(geometry):
        shell = []
        for face_index, face in enumerate(faces):
            shell.append(
                {
                    "rings": [
                        [
                            list(
                                grid.real(
                                    tuple(
                                        int(round(float(v)))
                                        for v in j["vertices"][int(index)]
                                    )
                                )
                            )
                            for index in ring
                        ]
                        for ring in face
                    ],
                    "raw": [[int(index) for index in ring] for ring in face],
                    "semantics": _semantics_index(
                        geometry, shell_index, face_index
                    ),
                    "material": {
                        name: _material_value(
                            geometry, shell_index, face_index, name
                        )
                        for name in geometry.get("material", {})
                    },
                    "texture": {
                        name: _texture_record(
                            geometry, shell_index, face_index, name
                        )
                        for name in geometry.get("texture", {})
                    },
                }
            )
        entry["shells"].append(shell)
    state["geometries"][text] = entry
    return entry


def _original_view(state, key):
    geometry = state["geometries"].get(_geometry_text(key[0], key[1]))
    if geometry is None:
        raise errors.CJInvalidOperation("The original geometry of face %s is missing" % (key,))
    shell_index = 0 if key[2] is None else key[2]
    try:
        source = geometry["shells"][shell_index][key[3]]
    except (IndexError, TypeError):
        raise errors.CJInvalidOperation("The original face %s is missing" % (key,))
    rings = [[tuple(point) for point in ring] for ring in source["rings"]]
    return {
        "key": key,
        "rings": rings,
        "projection": FaceProjection(rings[0]),
        "semantics": copy.deepcopy(source.get("semantics")),
        "materials": copy.deepcopy(source.get("material", {})),
        "textures": copy.deepcopy(source.get("texture", {})),
    }


def _locate_face(j, state, key):
    geometry = state["geometries"].get(_geometry_text(key[0], key[1]))
    if geometry is None:
        return None
    geometry_type = j["CityObjects"][key[0]]["geometry"][key[1]]["type"]
    shell_index = 0 if key[2] is None else key[2]
    if geometry_type in ("MultiSurface", "CompositeSurface"):
        current = j["CityObjects"][key[0]]["geometry"][key[1]]["boundaries"]
    else:
        current = j["CityObjects"][key[0]]["geometry"][key[1]]["boundaries"][shell_index]
    original_faces = geometry["shells"][shell_index]
    position = 0
    for face_index, original in enumerate(original_faces):
        face_key_here = (key[0], key[1], key[2], face_index)
        entry = state["faces"].get(key_to_string(face_key_here))
        if entry and entry.get("status") == "done":
            position += len(entry.get("triangles", []))
            continue
        if face_index == key[3]:
            if position >= len(current):
                return None
            return shell_index if key[2] is not None else None, position
        position += 1
    return None


def _triangle_contains(point, triangle):
    a, b, c = (_point3(corner) for corner in triangle)
    if _same(point, a, 1e-6) or _same(point, b, 1e-6) or _same(point, c, 1e-6):
        return True
    v0 = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    v1 = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    normal = (
        v0[1] * v1[2] - v0[2] * v1[1],
        v0[2] * v1[0] - v0[0] * v1[2],
        v0[0] * v1[1] - v0[1] * v1[0],
    )
    normal_length = math.sqrt(sum(value * value for value in normal))
    if normal_length < 1e-14:
        return False
    v2 = (point[0] - a[0], point[1] - a[1], point[2] - a[2])
    distance = abs(
        normal[0] * v2[0] + normal[1] * v2[1] + normal[2] * v2[2]
    ) / normal_length
    if distance > 1e-6:
        return False
    dot00 = sum(v0[i] * v0[i] for i in range(3))
    dot01 = sum(v0[i] * v1[i] for i in range(3))
    dot02 = sum(v0[i] * v2[i] for i in range(3))
    dot11 = sum(v1[i] * v1[i] for i in range(3))
    dot12 = sum(v1[i] * v2[i] for i in range(3))
    denominator = dot00 * dot11 - dot01 * dot01
    if abs(denominator) < 1e-14:
        return False
    inverse = 1.0 / denominator
    u = (dot11 * dot02 - dot01 * dot12) * inverse
    v = (dot00 * dot12 - dot01 * dot02) * inverse
    return u >= -1e-7 and v >= -1e-7 and u + v <= 1 + 1e-7


def unlock_face(cm, reference):
    """Unlock a face that an earlier delivery locked."""
    key = face_key(reference)
    state = _state(cm.j)
    entry = state["faces"].get(key_to_string(key))
    if entry is None or entry.get("status") != "locked":
        return False
    entry["status"] = "unlocked"
    entry["unlocked_at"] = int(state.get("deliveries", 0))
    return True


def lock_face(cm, reference):
    """Mark a face as locked without changing its geometry."""
    key = face_key(reference)
    state = _state(cm.j)
    entry = state["faces"].setdefault(key_to_string(key), {})
    entry.update(
        {
            "object": key[0],
            "geometry": key[1],
            "shell": key[2],
            "face": key[3],
            "status": "locked",
        }
    )
    # waiting faces that only wanted this face released can now proceed
    for pending_key, pending_entry in list(state["pending"].items()):
        unlock = pending_entry.get("unlock", [])
        if key_to_string(key) in unlock:
            state["pending"].pop(pending_key, None)
    return True


def pending_faces(cm):
    """Return pending faces together with the edges that wait for an unlock."""
    state = _state(cm.j)
    result = []
    for key_text, entry in state.get("pending", {}).items():
        item = copy.deepcopy(entry)
        item["face"] = key_text
        result.append(item)
    return result


def intake_status(cm):
    """Return the intake ledger stored in the model."""
    state = _state(cm.j)
    return {
        "lod": state.get("lod"),
        "deliveries": state.get("deliveries", 0),
        "faces": copy.deepcopy(state.get("faces", {})),
        "pending": copy.deepcopy(state.get("pending", {})),
    }


def intake_lookup(cm, point):
    """Return the triangles containing ``point`` with their provenance."""
    target = _point3(point)
    state = _state(cm.j)
    result = []
    for identifier, entry in state.get("triangles", {}).items():
        triangle = entry.get("triangle")
        if not triangle:
            continue
        if not _triangle_contains(target, triangle):
            continue
        item = copy.deepcopy(entry)
        item["id"] = identifier
        item["face"] = string_to_key(identifier.split("#")[0])
        result.append(item)
    return result


def _face_registry(j, state, lod, grid):
    """All original faces of ``lod`` with their original rings and indices."""
    registry = {}
    for object_id, city_object in j.get("CityObjects", {}).items():
        for geometry_index, geometry in enumerate(city_object.get("geometry", [])):
            if str(geometry.get("lod")) != lod:
                continue
            entry = _ensure_geometry(j, state, object_id, geometry_index, grid)
            if entry is None:
                continue
            for shell_position, shell in enumerate(entry["shells"]):
                shell_index = (
                    None
                    if entry["type"] in ("MultiSurface", "CompositeSurface")
                    else shell_position
                )
                for face_index, source in enumerate(shell):
                    key = (object_id, geometry_index, shell_index, face_index)
                    registry[key] = {
                        "key": key,
                        "rings": [
                            [tuple(point) for point in ring]
                            for ring in source["rings"]
                        ],
                        "raw": [
                            [int(index) for index in ring]
                            for ring in source.get("raw", [])
                        ],
                    }
    return registry


def _seam_outer_hits(view, seam):
    projection = view["projection"]
    rings = view["rings"]
    a = projection.project(seam[0])
    b = projection.project(seam[1])
    if _length(a, b) <= TOL:
        return []
    hits = []
    outer = rings[0]
    for index, c in enumerate(outer):
        d = outer[(index + 1) % len(outer)]
        c2 = projection.project(c)
        d2 = projection.project(d)
        hit = _segment_intersection(a, b, c2, d2)
        if hit is None:
            continue
        t, u = hit
        point2 = _interpolate(a, b, t)
        point3 = projection.unproject(point2)
        if _same(point3, c, 1e-6) or _same(point3, d, 1e-6):
            continue
        if not _on_segment(point2, c2, d2):
            continue
        key = _round_point(point3)
        if any(_same(point3, item["point"], 1e-6) for item in hits):
            continue
        hits.append(
            {
                "point": point3,
                "edge": (c, d),
                "raw_edge": (index, (index + 1) % len(outer)),
            }
        )
    return hits


def _find_shared_faces(registry, key, edge_raw, edge_coords, lod):
    """Faces that topologically share ``edge_raw`` with reversed winding.

    ``edge_raw`` holds the two original vertex indices of the edge on the source
    face.  Edge identity is based on the indices, not on coincident
    coordinates, so a face that merely sits at the same place is not touched.
    """
    matches = []
    for other_key, other in registry.items():
        if other_key == key:
            continue
        for ring in other.get("raw", []):
            for index, u in enumerate(ring):
                v = ring[(index + 1) % len(ring)]
                if u == edge_raw[1] and v == edge_raw[0]:
                    matches.append(other_key)
                    break
            else:
                continue
            break
    return matches


def run_intake(cm, order, lod=None):
    """Apply an intake order to a CityJSON model."""
    parsed = order if isinstance(order, IntakeOrder) else IntakeOrder(order, lod)
    j = cm.j
    state = _state(j)
    if state.get("lod") is None:
        state["lod"] = parsed.lod
    elif str(state.get("lod")) != parsed.lod:
        raise errors.CJInvalidOperation(
            "This output belongs to LoD %s, not LoD %s"
            % (state.get("lod"), parsed.lod)
        )

    for key in parsed.unlock:
        unlock_face(cm, key)
    for entry in parsed.faces:
        if entry.get("locked"):
            text = key_to_string(entry["key"])
            existing = state["faces"].get(text)
            if existing is None or existing.get("status") not in ("unlocked", "done"):
                lock_face(cm, entry["key"])
    for key in parsed.locked:
        text = key_to_string(key)
        existing = state["faces"].get(text)
        if existing is None or existing.get("status") not in ("unlocked", "done"):
            lock_face(cm, key)

    grid = VertexGrid(j)
    registry = _face_registry(j, state, parsed.lod, grid)
    uv_store = UVStore(j)

    requested = []
    seams_by_face = {}
    for entry in parsed.faces:
        key = entry["key"]
        if key not in requested:
            requested.append(key)
        seams_by_face.setdefault(key, [])
        seams_by_face[key].extend(entry.get("seams", []))
        seams_by_face[key].extend(parsed.seams_for(key))
    for item in parsed.seams:
        if item["face"] is None:
            continue
        key = item["face"]
        if key not in seams_by_face:
            seams_by_face[key] = []
            requested.append(key)
        if item["segment"] not in seams_by_face[key]:
            seams_by_face[key].append(item["segment"])

    for key in seams_by_face:
        if key not in registry:
            raise errors.CJInvalidOperation(
                "Face %s is not in LoD %s" % (key, parsed.lod)
            )

    extra_points = {key: [] for key in registry}
    dependencies = {key: set() for key in registry}
    evidence = {key: [] for key in registry}
    dependency_edges = {key: [] for key in registry}
    for key in requested:
        view = _original_view(state, key)
        for seam in seams_by_face.get(key, []):
            for hit in _seam_outer_hits(view, seam):
                raw_ring = registry[key].get("raw", [])
                raw_edge = None
                if raw_ring:
                    index = hit["raw_edge"][0]
                    raw_edge = (raw_ring[0][index], raw_ring[0][(index + 1) % len(raw_ring[0])])
                shared = _find_shared_faces(
                    registry, key, raw_edge, hit["edge"], parsed.lod
                )
                if shared:
                    source_evidence = {
                        "edge": [
                            [round(float(v), 9) for v in hit["edge"][0]],
                            [round(float(v), 9) for v in hit["edge"][1]],
                        ],
                        "point": [round(float(v), 9) for v in hit["point"]],
                        "role": "shared-edge",
                    }
                    if not any(
                        _same(item["point"], source_evidence["point"])
                        and _same(item["edge"][0], source_evidence["edge"][0])
                        and _same(item["edge"][1], source_evidence["edge"][1])
                        for item in evidence[key]
                    ):
                        evidence[key].append(source_evidence)
                for other in shared:
                    dependencies.setdefault(key, set()).add(other)
                    dependencies.setdefault(other, set()).add(key)
                    record = {
                        "edge": [
                            [round(float(v), 9) for v in hit["edge"][0]],
                            [round(float(v), 9) for v in hit["edge"][1]],
                        ],
                        "point": [round(float(v), 9) for v in hit["point"]],
                        "face": key_to_string(key),
                    }
                    if not any(
                        _same(item["point"], record["point"])
                        and _same(item["edge"][0], record["edge"][0])
                        and _same(item["edge"][1], record["edge"][1])
                        for item in dependency_edges[other]
                    ):
                        dependency_edges[other].append(record)
                    if not any(_same(hit["point"], point) for point in extra_points[other]):
                        extra_points[other].append(hit["point"])
                    evidence[other].append(
                        {
                            "edge": [
                                [round(float(v), 9) for v in hit["edge"][0]],
                                [round(float(v), 9) for v in hit["edge"][1]],
                            ],
                            "point": [round(float(v), 9) for v in hit["point"]],
                            "from": key_to_string(key),
                        }
                    )

    # Faces connected through a shared cut edge form one unit: if any face of
    # a unit is locked, the whole unit waits.  This keeps the two sides of an
    # edge at the same stage of the delivery.
    worklist = list(requested)
    for key in requested:
        for neighbour in dependencies.get(key, set()):
            if neighbour not in worklist:
                worklist.append(neighbour)
    for key in list(worklist):
        if key not in seams_by_face:
            for other in _split_point_faces(registry, key, extra_points.get(key, [])):
                if other not in worklist:
                    worklist.append(other)

    def component_of(start):
        seen = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            for neighbour in dependencies.get(current, set()):
                if neighbour not in seen:
                    stack.append(neighbour)
            if current not in seams_by_face and current in registry:
                for neighbour in _split_point_faces(
                    registry, current, extra_points.get(current, [])
                ):
                    if neighbour not in seen:
                        stack.append(neighbour)
        return seen

    blocked = set()
    for key in worklist:
        if key in blocked:
            continue
        unit = component_of(key)
        locked_unit = sorted(
            member for member in unit if _is_locked(state, member)
        )
        if not locked_unit:
            continue
        for member in unit:
            if _is_done(state, member) or member in blocked:
                continue
            if _is_locked(state, member):
                continue
            _set_pending(
                state,
                member,
                locked_unit,
                seams_by_face.get(member, []),
                extra_points.get(member, []),
                evidence.get(member, []),
                dependency_edges.get(member, []),
            )
            blocked.add(member)

    processed = []
    skipped = []
    guard = 0
    while worklist and guard < 100000:
        guard += 1
        key = worklist.pop(0)
        if _is_done(state, key):
            state["pending"].pop(key_to_string(key), None)
            continue
        if _is_locked(state, key):
            skipped.append(key)
            continue
        if key in blocked:
            skipped.append(key)
            continue
        seams = seams_by_face.get(key, [])
        points = extra_points.get(key, [])
        neighbours = set(dependencies.get(key, set()))
        if key not in seams_by_face:
            # faces brought in only by a shared-edge split point
            for other in _split_point_faces(registry, key, points):
                neighbours.add(other)
                for point in points:
                    if not any(_same(point, existing) for existing in extra_points[other]):
                        extra_points[other].append(point)
        locked_neighbours = sorted(
            neighbour
            for neighbour in neighbours
            if _is_locked(state, neighbour)
        )
        if locked_neighbours:
            _set_pending(
                state,
                key,
                locked_neighbours,
                seams,
                points,
                evidence.get(key, []),
                dependency_edges.get(key, []),
            )
            skipped.append(key)
            continue
        _triangulate_face(cm, state, key, grid, uv_store, seams, points)
        state["pending"].pop(key_to_string(key), None)
        processed.append(key)
        for neighbour in neighbours:
            if not _is_done(state, neighbour) and neighbour not in worklist:
                worklist.append(neighbour)

    uv_store.commit()
    state["deliveries"] = int(state.get("deliveries", 0)) + 1
    state["lod"] = parsed.lod
    return {
        "lod": parsed.lod,
        "processed": processed,
        "skipped": skipped,
        "pending": list(state["pending"]),
    }


def _split_point_faces(registry, key, points):
    """Faces that share a boundary edge containing one of ``points``."""
    view = registry.get(key)
    if view is None:
        return []
    result = set()
    raw_rings = view.get("raw") or []
    for ring_index, ring in enumerate(view["rings"]):
        raw = raw_rings[ring_index] if ring_index < len(raw_rings) else None
        for index, u in enumerate(ring):
            v = ring[(index + 1) % len(ring)]
            for point in points:
                if not _on_segment(point, u, v):
                    continue
                for other_key, other in registry.items():
                    if other_key == key:
                        continue
                    for other_index, other_ring in enumerate(other["rings"]):
                        other_raw = other.get("raw") or []
                        raw_other = (
                            other_raw[other_index]
                            if other_index < len(other_raw)
                            else None
                        )
                        for position, a in enumerate(other_ring):
                            b = other_ring[(position + 1) % len(other_ring)]
                            if raw is not None and raw_other is not None:
                                shared = (
                                    raw_other[position] == raw[(index + 1) % len(raw)]
                                    and raw_other[(position + 1) % len(raw_other)]
                                    == raw[index]
                                )
                                if not shared:
                                    continue
                            elif not (_same(a, v) and _same(b, u)):
                                continue
                            result.add(other_key)
    return result


def _is_locked(state, key):
    entry = state["faces"].get(key_to_string(key))
    return bool(entry and entry.get("status") == "locked")


def _is_done(state, key):
    entry = state["faces"].get(key_to_string(key))
    return bool(entry and entry.get("status") == "done")


def _set_pending(state, key, neighbours, seams, points, evidence, causal_edges=()):
    edges = []
    for seam in seams:
        edges.append(
            {
                "segment": [
                    [round(float(value), 9) for value in seam[0]],
                    [round(float(value), 9) for value in seam[1]],
                ]
            }
        )
    for point in points:
        edges.append({"point": [round(float(value), 9) for value in point]})
    pending_points = [[round(float(value), 9) for value in point] for point in points]
    for item in evidence:
        edges.append(copy.deepcopy(item))
        point = item.get("point")
        if point and not any(_same(point, existing) for existing in pending_points):
            pending_points.append([round(float(value), 9) for value in point])
    for item in causal_edges:
        record = copy.deepcopy(item)
        record.setdefault("role", "shared-edge")
        record.setdefault("from", "neighbour")
        if record not in edges:
            edges.append(record)
    state["pending"][key_to_string(key)] = {
        "object": key[0],
        "geometry": key[1],
        "shell": key[2],
        "face": key[3],
        "neighbour": [key_to_string(neighbour) for neighbour in neighbours],
        "unlock": [key_to_string(neighbour) for neighbour in neighbours],
        "reason": "locked",
        "edge": edges,
        "points": pending_points,
    }


def _triangulate_face(cm, state, key, grid, uv_store, seams, extra_points):
    view = _original_view(state, key)
    projection = view["projection"]
    rings = view["rings"]

    def canonical(point):
        return grid.canonical(point)

    seams = [(canonical(seam[0]), canonical(seam[1])) for seam in seams]
    extra_points = [canonical(point) for point in extra_points]

    rings2d = [[projection.project(point) for point in ring] for ring in rings]
    seams2d = [
        (projection.project(seam[0]), projection.project(seam[1])) for seam in seams
    ]
    extra2d = _dedupe([projection.project(point) for point in extra_points])
    triangles2d = _cut_polygon(rings2d, seams2d, extra2d)
    raw_triangles = [
        tuple(projection.unproject(point) for point in triangle)
        for triangle in triangles2d
    ]
    triangles = [
        tuple(canonical(point) for point in triangle) for triangle in raw_triangles
    ]

    geometry = cm.j["CityObjects"][key[0]]["geometry"][key[1]]
    located = _locate_face(cm.j, state, key)
    if located is None:
        raise errors.CJInvalidOperation(
            "Cannot find face %s in the current model" % (key,)
        )
    shell_index, face_index = located

    pieces = [[[grid.index(point) for point in triangle]] for triangle in triangles]
    if shell_index is None:
        geometry["boundaries"][face_index : face_index + 1] = pieces
    else:
        shell = geometry["boundaries"][shell_index]
        shell[face_index : face_index + 1] = pieces

    if view["semantics"] is not None:
        values = _values_for_shell(geometry["semantics"], shell_index)
        if values is not None:
            values[face_index : face_index + 1] = [
                copy.deepcopy(view["semantics"]) for _ in pieces
            ]
    for name in geometry.get("material", {}):
        container = geometry["material"][name]
        if "value" in container:
            continue
        values = _values_for_shell(container, shell_index)
        if values is None:
            continue
        value = view["materials"].get(name)
        values[face_index : face_index + 1] = [
            copy.deepcopy(value) for _ in pieces
        ]

    vertices_texture = cm.j.get("appearance", {}).get("vertices-texture")
    texture_fields = {}
    for name, record in view["textures"].items():
        field = TextureField(record, rings, vertices_texture)
        if field.valid:
            texture_fields[name] = field

    provenance = []
    texture_by_triangle = {}
    for triangle in triangles:
        texture_values = {}
        corners = []
        for point in triangle:
            corner = {"point": list(point), "textures": {}}
            for name, field in texture_fields.items():
                uv, source = _uv_for_point(point, rings, field)
                if uv is not None:
                    corner["textures"][name] = {
                        "uv": [round(float(uv[0]), 9), round(float(uv[1]), 9)],
                        "source": source,
                    }
            corners.append(corner)
        for name, field in texture_fields.items():
            uvs = []
            for corner in corners:
                info = corner["textures"].get(name)
                if info is None:
                    uvs = None
                    break
                uvs.append(uv_store.index(info["uv"]))
            if uvs is None:
                texture_values[name] = [[None]]
            elif field.has_index:
                texture_values[name] = [[field.texture_index] + uvs]
            else:
                texture_values[name] = [uvs]
        for name in view["textures"]:
            if name not in texture_values:
                texture_values[name] = [[None]]
        texture_by_triangle[triangle] = texture_values
        provenance.append(
            {
                "triangle": [list(point) for point in triangle],
                "face": {
                    "object": key[0],
                    "geometry": key[1],
                    "shell": key[2],
                    "face": key[3],
                },
                "corners": corners,
                "uv": {
                    name: [
                        corner["textures"].get(name, {}).get("uv")
                        for corner in corners
                    ]
                    for name in view["textures"]
                },
                "sources": {
                    name: [
                        corner["textures"].get(name, {}).get("source")
                        for corner in corners
                    ]
                    for name in view["textures"]
                },
                "texture_values": texture_values,
            }
        )

    if "texture" in geometry:
        for name in list(geometry["texture"]):
            container = geometry["texture"][name]
            if "value" in container:
                continue
            values = _values_for_shell(container, shell_index)
            if values is None:
                continue
            replacement = []
            for triangle in triangles:
                value = texture_by_triangle[triangle].get(name, [[None]])
                replacement.append(copy.deepcopy(value))
            values[face_index : face_index + 1] = replacement

    entry = state["faces"].setdefault(key_to_string(key), {})
    entry.update(
        {
            "object": key[0],
            "geometry": key[1],
            "shell": key[2],
            "face": key[3],
            "status": "done",
            "delivery": int(state.get("deliveries", 0)) + 1,
            "triangles": [[list(point) for point in triangle] for triangle in triangles],
            "material": copy.deepcopy(view["materials"]),
            "texture": copy.deepcopy(view["textures"]),
            "semantics": copy.deepcopy(view["semantics"]),
        }
    )

    base = key_to_string(key)
    for index, item in enumerate(provenance):
        identifier = base + "#" + str(index)
        suffix = 0
        while identifier in state["triangles"]:
            suffix += 1
            identifier = base + "#" + str(index) + ":" + str(suffix)
        state["triangles"][identifier] = item

    _update_bbox(cm)
    return entry


def _update_bbox(cm):
    bbox = cm.calculate_bbox()
    if "metadata" in cm.j:
        cm.j["metadata"]["geographicalExtent"] = bbox
