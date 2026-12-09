"""Small, dependency-free 3D math used by the garment composer.

Transforms are row-major 4x4 matrices stored as 16 floats.  The only thing the
composer needs beyond point/vector application is the orientation sign of the
linear part (a mirrored piece has negative determinant) and the inverse
transpose used to transform shading normals.
"""

from __future__ import annotations

import math
from typing import Iterable, List, Sequence, Tuple

Vec3 = Sequence[float]
Mat4 = Sequence[float]

EPS = 1e-9


def identity_matrix() -> List[float]:
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def translation_matrix(offset: Vec3) -> List[float]:
    tx, ty, tz = (float(v) for v in offset)
    return [
        1.0, 0.0, 0.0, tx,
        0.0, 1.0, 0.0, ty,
        0.0, 0.0, 1.0, tz,
        0.0, 0.0, 0.0, 1.0,
    ]


def scale_matrix(scale: Vec3) -> List[float]:
    sx, sy, sz = (float(v) for v in scale)
    return [
        sx, 0.0, 0.0, 0.0,
        0.0, sy, 0.0, 0.0,
        0.0, 0.0, sz, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mirror_matrix(axis: str = "x", translation: Vec3 = (0.0, 0.0, 0.0)) -> List[float]:
    """Reflection across the plane perpendicular to ``axis`` through origin,
    followed by ``translation``."""
    axis = axis.lower()
    if axis not in ("x", "y", "z"):
        raise ValueError("mirror axis must be one of 'x', 'y', 'z', got %r" % axis)
    linear = [1.0, 1.0, 1.0]
    linear["xyz".index(axis)] = -1.0
    matrix = scale_matrix(linear)
    translated = translation_matrix(translation)
    return mat4_mul(translated, matrix)


def rotation_z_matrix(angle_radians: float) -> List[float]:
    cosine = math.cos(angle_radians)
    sine = math.sin(angle_radians)
    return [
        cosine, -sine, 0.0, 0.0,
        sine, cosine, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mat4_mul(left: Mat4, right: Mat4) -> List[float]:
    """Multiply two row-major 4x4 matrices (``left * right``)."""
    result = [0.0] * 16
    for row in range(4):
        for col in range(4):
            total = 0.0
            for k in range(4):
                total += left[row * 4 + k] * right[k * 4 + col]
            result[row * 4 + col] = total
    return result


def mat4_from_rows(rows: Iterable[Sequence[float]]) -> List[float]:
    matrix: List[float] = []
    for row in rows:
        values = list(row)
        if len(values) != 4:
            raise ValueError("each matrix row must have 4 entries")
        matrix.extend(float(v) for v in values)
    if len(matrix) != 16:
        raise ValueError("a 4x4 matrix needs 4 rows")
    return matrix


def apply_point(matrix: Mat4, point: Vec3) -> List[float]:
    x, y, z = float(point[0]), float(point[1]), float(point[2])
    return [
        matrix[0] * x + matrix[1] * y + matrix[2] * z + matrix[3],
        matrix[4] * x + matrix[5] * y + matrix[6] * z + matrix[7],
        matrix[8] * x + matrix[9] * y + matrix[10] * z + matrix[11],
    ]


def apply_direction(matrix: Mat4, direction: Vec3) -> List[float]:
    x, y, z = float(direction[0]), float(direction[1]), float(direction[2])
    return [
        matrix[0] * x + matrix[1] * y + matrix[2] * z,
        matrix[4] * x + matrix[5] * y + matrix[6] * z,
        matrix[8] * x + matrix[9] * y + matrix[10] * z,
    ]


def linear_part(matrix: Mat4) -> List[float]:
    return [
        matrix[0], matrix[1], matrix[2],
        matrix[4], matrix[5], matrix[6],
        matrix[8], matrix[9], matrix[10],
    ]


def determinant3(matrix3: Sequence[float]) -> float:
    a, b, c, d, e, f, g, h, i = (float(v) for v in matrix3)
    return (
        a * (e * i - f * h)
        - b * (d * i - f * g)
        + c * (d * h - e * g)
    )


def matrix_determinant(matrix: Mat4) -> float:
    return determinant3(linear_part(matrix))


def is_mirror(matrix: Mat4, tolerance: float = 1e-10) -> bool:
    """A signed placement is mirrored when its linear determinant is negative."""
    return matrix_determinant(matrix) < -tolerance


def inverse_transpose3(matrix3: Sequence[float]) -> List[float]:
    """Inverse-transpose of a 3x3 row-major matrix (the normal matrix)."""
    a, b, c, d, e, f, g, h, i = (float(v) for v in matrix3)
    determinant = determinant3(matrix3)
    if abs(determinant) < EPS:
        raise ValueError("cannot transform normals with a singular transform")

    inv = [
        (e * i - f * h) / determinant,
        (c * h - b * i) / determinant,
        (b * f - c * e) / determinant,
        (f * g - d * i) / determinant,
        (a * i - c * g) / determinant,
        (c * d - a * f) / determinant,
        (d * h - e * g) / determinant,
        (b * g - a * h) / determinant,
        (a * e - b * d) / determinant,
    ]
    # Inverse of a row-major matrix is the transpose of the cofactor matrix;
    # the list above is the cofactor matrix flattened row-major, so transpose.
    return [
        inv[0], inv[3], inv[6],
        inv[1], inv[4], inv[7],
        inv[2], inv[5], inv[8],
    ]


def transform_normal(matrix: Mat4, normal: Vec3) -> List[float]:
    """Transform a shading normal with the inverse-transpose normal matrix and
    normalize the result."""
    normal_matrix = inverse_transpose3(linear_part(matrix))
    x, y, z = float(normal[0]), float(normal[1]), float(normal[2])
    transformed = [
        normal_matrix[0] * x + normal_matrix[1] * y + normal_matrix[2] * z,
        normal_matrix[3] * x + normal_matrix[4] * y + normal_matrix[5] * z,
        normal_matrix[6] * x + normal_matrix[7] * y + normal_matrix[8] * z,
    ]
    return normalize(transformed)


def add(left: Vec3, right: Vec3) -> List[float]:
    return [float(left[i]) + float(right[i]) for i in range(3)]


def subtract(left: Vec3, right: Vec3) -> List[float]:
    return [float(left[i]) - float(right[i]) for i in range(3)]


def scale_vector(vector: Vec3, factor: float) -> List[float]:
    return [float(v) * float(factor) for v in vector]


def dot(left: Vec3, right: Vec3) -> float:
    return sum(float(left[i]) * float(right[i]) for i in range(3))


def cross(left: Vec3, right: Vec3) -> List[float]:
    ax, ay, az = (float(v) for v in left)
    bx, by, bz = (float(v) for v in right)
    return [
        ay * bz - az * by,
        az * bx - ax * bz,
        ax * by - ay * bx,
    ]


def length(vector: Vec3) -> float:
    return math.sqrt(dot(vector, vector))


def normalize(vector: Vec3, fallback: Vec3 = (0.0, 0.0, 1.0)) -> List[float]:
    magnitude = length(vector)
    if magnitude < EPS:
        return [float(v) for v in fallback]
    return [float(v) / magnitude for v in vector]


def close_points(left: Vec3, right: Vec3, tolerance: float = 1e-6) -> bool:
    """Coordinate equality with a scale-aware tolerance for transformed data."""
    scale = max(1.0, max(abs(float(v)) for v in left), max(abs(float(v)) for v in right))
    limit = tolerance * scale
    return all(abs(float(left[i]) - float(right[i])) <= limit for i in range(3))


def polygon_geometric_normal(points: Sequence[Vec3]) -> List[float]:
    """Newell's normal for a polygon given in winding order."""
    normal = [0.0, 0.0, 0.0]
    count = len(points)
    for index in range(count):
        current = points[index]
        following = points[(index + 1) % count]
        normal[0] += (current[1] - following[1]) * (current[2] + following[2])
        normal[1] += (current[2] - following[2]) * (current[0] + following[0])
        normal[2] += (current[0] - following[0]) * (current[1] + following[1])
    return normalize(normal)


def polygon_area(points: Sequence[Vec3]) -> float:
    """Absolute polygon area via the cross-product sum (Newell magnitude / 2)."""
    normal = [0.0, 0.0, 0.0]
    count = len(points)
    for index in range(count):
        current = points[index]
        following = points[(index + 1) % count]
        normal[0] += current[1] * following[2] - current[2] * following[1]
        normal[1] += current[2] * following[0] - current[0] * following[2]
        normal[2] += current[0] * following[1] - current[1] * following[0]
    return 0.5 * length(normal)


def triangle_area(first: Vec3, second: Vec3, third: Vec3) -> float:
    return 0.5 * length(cross(subtract(second, first), subtract(third, first)))


def canonical_number(value: float, digits: int = 6) -> str:
    """Stable OBJ number formatting that keeps exact-looking decimals tidy."""
    rounded = round(float(value), digits)
    if rounded == int(rounded):
        return str(int(rounded))
    return ("%.{0}f".format(digits) % rounded).rstrip("0").rstrip(".")
