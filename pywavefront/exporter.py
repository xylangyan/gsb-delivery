# ----------------------------------------------------------------------------
# PyWavefront
# Copyright (c) 2018 Kurt Yoder
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
#
#  * Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
#  * Neither the name of PyWavefront nor the names of its
#    contributors may be used to endorse or promote products
#    derived from this software without specific prior written
#    permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS
# FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
# COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT,
# INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN
# ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.
# ----------------------------------------------------------------------------
"""Local delivery entry point for planar OBJ outline batches.

Reads a batch of planar, oriented simple polygon outlines from an OBJ file
(using the stock PyWavefront parser), applies the approved per-group
first-corner rotations and approved diagonal splits, and writes a delivery
OBJ that the normal reading entry (``pywavefront.Wavefront``) can reopen.

Rules implemented here:

* Every group of faces shares one first-corner rotation. The rotation count
  is measured from the original first corner of each unsplit face.
* An approved split cuts a face along a diagonal between two original
  corners into two sub-faces. Sub-faces with more than three corners follow
  the same rotation rule, measured from the sub-face first corner registered
  in the approval. Triangles only need to keep their oriented order.
* Corner order may only be rotated cyclically: never reversed, corners keep
  their vertex/texture/normal references, and no points are added.
* The arrangement with the fewest delivered ``f`` lines wins. Ties are
  broken by the original face order registered in the approval (earlier
  faces stay whole when possible), then by approval rotation order.
* Every delivered triangle can be traced back to its original face and
  original face corners (see the generated report).
* Validation reopens the delivered OBJ with the stock reader and checks the
  oriented triangles against the original outlines: boundary edges must
  match, interiors must not overlap, and nothing may leave the original
  outline. Equal total area alone is not accepted.

Approval file format (JSON)::

    {
      "groups": [
        {
          "name": "group-0",
          "faces": [0, 1],              // original face indices, file order
          "rotations": [0, 1],          // allowed rotation counts
          "splits": [                   // optional
            {"face": 0, "diagonal": [0, 2], "first": [0, 2]}
          ]
        }
      ]
    }

``diagonal`` holds two original corner indices of the face. ``first`` is
optional and registers the first original corner of each sub-face (chain
from the first diagonal corner to the second, and the complementary chain);
it defaults to the diagonal corners themselves.

CLI::

    python -m pywavefront.exporter input.obj --approval approval.json \
        --output delivery.obj --report report.json

Exit codes: 0 delivered and validated, 1 usage/IO error, 2 no compatible
rotation (the report carries the incompatible rotation evidence), 3 the
delivery failed validation.
"""
import argparse
import gzip
import json
import sys
from collections import defaultdict, namedtuple

from pathlib import Path

from pywavefront import Wavefront

GEOM_TOL = 1e-9
KEY_DIGITS = 9

Corner = namedtuple('Corner', 'v t n')


class ExportError(Exception):
    """Fatal problem with the input, the approval, or the delivery."""


class GroupInfeasible(ExportError):
    """No approved rotation works for every face of a group."""

    def __init__(self, group_name, evidence):
        self.group_name = group_name
        self.evidence = evidence
        parts = ['face {} admits rotations {}'.format(e['face'], e['valid_rotations'])
                 for e in evidence]
        super(GroupInfeasible, self).__init__(
            "group '{}': no common rotation ({})".format(group_name, '; '.join(parts)))


# ---------------------------------------------------------------------------
# 2D geometry helpers (faces are planar; each face is projected once)
# ---------------------------------------------------------------------------

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1])


def _cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _sign(value):
    return 1.0 if value >= 0 else -1.0


def tri_signed_area(a, b, c):
    return 0.5 * _cross(_sub(b, a), _sub(c, a))


def signed_area(poly):
    total = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        total += x1 * y2 - x2 * y1
    return 0.5 * total


def newell_normal(points):
    nx = ny = nz = 0.0
    for i in range(len(points)):
        x1, y1, z1 = points[i][:3]
        x2, y2, z2 = points[(i + 1) % len(points)][:3]
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    return (nx, ny, nz)


def project_points(points):
    """Drop the dominant normal axis to get stable 2D coordinates."""
    normal = newell_normal(points)
    axis = max(range(3), key=lambda i: abs(normal[i]))
    if axis == 0:
        return [(p[1], p[2]) for p in points]
    if axis == 1:
        return [(p[0], p[2]) for p in points]
    return [(p[0], p[1]) for p in points]


def point_on_segment(p, a, b, tol):
    ab = _sub(b, a)
    ap = _sub(p, a)
    scale = max(1.0, abs(ab[0]), abs(ab[1]))
    if abs(_cross(ab, ap)) > tol * scale:
        return False
    dot = ab[0] * ap[0] + ab[1] * ap[1]
    if dot < -tol * scale:
        return False
    return dot <= ab[0] * ab[0] + ab[1] * ab[1] + tol * scale


def point_in_polygon(poly, p, tol):
    """Ray casting; points on the boundary count as inside."""
    for i in range(len(poly)):
        if point_on_segment(p, poly[i], poly[(i + 1) % len(poly)], tol):
            return True
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > p[1]) != (y2 > p[1]):
            x_cross = x1 + (p[1] - y1) * (x2 - x1) / (y2 - y1)
            if x_cross > p[0]:
                inside = not inside
    return inside


def _line_intersect(p1, p2, p3, p4):
    d = _cross(_sub(p2, p1), _sub(p4, p3))
    if abs(d) < 1e-30:
        return p1
    t = _cross(_sub(p3, p1), _sub(p4, p3)) / d
    return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))


def clip_polygon(subject, clip, orientation, tol):
    """Sutherland-Hodgman clip of subject against a convex clip polygon."""
    out = list(subject)
    for i in range(len(clip)):
        a = clip[i]
        b = clip[(i + 1) % len(clip)]
        edge = _sub(b, a)
        inp = out
        out = []
        if not inp:
            break
        prev = inp[-1]
        prev_in = orientation * _cross(edge, _sub(prev, a)) >= -tol
        for cur in inp:
            cur_in = orientation * _cross(edge, _sub(cur, a)) >= -tol
            if cur_in != prev_in:
                out.append(_line_intersect(prev, cur, a, b))
            if cur_in:
                out.append(cur)
            prev, prev_in = cur, cur_in
    return out


def triangle_intersection_area(t1, t2, orientation, tol):
    clip = t2
    if orientation * signed_area(clip) < 0:
        clip = [clip[0], clip[2], clip[1]]
    clipped = clip_polygon(t1, clip, orientation, tol)
    if len(clipped) < 3:
        return 0.0
    return abs(signed_area(clipped))


# ---------------------------------------------------------------------------
# Fan / diagonal validity, memoized per unique outline
# ---------------------------------------------------------------------------

def chain_indices(n, i, j):
    """Cyclic corner indices from i to j inclusive."""
    out = [i]
    while out[-1] != j:
        out.append((out[-1] + 1) % n)
    return out


def rotated(seq, k):
    k = k % len(seq)
    return list(seq[k:]) + list(seq[:k])


class GeometryCache:
    """Memoized fan/diagonal validity keyed by outline coordinates.

    Long batches repeat the same outline with distinct corner sources; the
    geometric verdict only depends on the coordinates, so each unique
    outline is examined once per rotation instead of rewriting candidate
    OBJ files.
    """

    def __init__(self):
        self._fan = {}
        self._diagonal = {}

    @staticmethod
    def _key(poly):
        return tuple((round(x, KEY_DIGITS), round(y, KEY_DIGITS)) for x, y in poly)

    def fan_valid(self, poly, start):
        """True when the fan from ``start`` stays inside the outline.

        Mirrors how the stock reader expands an n-gon: triangles
        (start, start+i, start+i+1). All of them must keep the outline
        orientation and their areas must add up to the outline area;
        otherwise the fan crosses a notch.
        """
        key = (self._key(poly), start % len(poly))
        verdict = self._fan.get(key)
        if verdict is None:
            verdict = self._fan_valid(poly, key[1])
            self._fan[key] = verdict
        return verdict

    @staticmethod
    def _fan_valid(poly, start):
        n = len(poly)
        area = signed_area(poly)
        scale = max(1.0, abs(area))
        tol = GEOM_TOL * scale
        if abs(area) <= tol:
            return False
        orientation = _sign(area)
        total = 0.0
        for i in range(1, n - 1):
            t = tri_signed_area(poly[start], poly[(start + i) % n], poly[(start + i + 1) % n])
            if orientation * t < -tol:
                return False
            total += t
        return abs(total - area) <= tol * n

    def diagonal_valid(self, poly, i, j):
        """True when the diagonal between corners i and j lies inside."""
        n = len(poly)
        i, j = i % n, j % n
        if i == j or (i + 1) % n == j or (j + 1) % n == i:
            return False
        key = (self._key(poly), min(i, j), max(i, j))
        verdict = self._diagonal.get(key)
        if verdict is None:
            verdict = self._diagonal_valid(poly, i, j)
            self._diagonal[key] = verdict
        return verdict

    @staticmethod
    def _diagonal_valid(poly, i, j):
        n = len(poly)
        area = signed_area(poly)
        scale = max(1.0, abs(area))
        tol = GEOM_TOL * scale
        orientation = _sign(area)
        area1 = signed_area([poly[k] for k in chain_indices(n, i, j)])
        area2 = signed_area([poly[k] for k in chain_indices(n, j, i)])
        if orientation * area1 <= tol or orientation * area2 <= tol:
            return False
        return abs(area1 + area2 - area) <= tol * n


# ---------------------------------------------------------------------------
# Source model: stock parse + original oriented corner sequences
# ---------------------------------------------------------------------------

def _iter_lines(path):
    path = Path(path)
    if path.suffix == '.gz':
        with gzip.open(str(path), mode='rt', encoding='utf-8') as handle:
            for line in handle:
                yield line
    else:
        with open(str(path), mode='r', encoding='utf-8') as handle:
            for line in handle:
                yield line


def _resolve_index(value, count):
    return value - 1 if value > 0 else count + value


def read_raw_faces(path, n_vertices, n_tex, n_normals):
    """Read the original f-statements as per-corner (v, vt, vn) indices.

    Indices are 0-based; missing vt/vn become None. This preserves the
    oriented corner sequence and the signed-off corner attributes, which
    ``collect_faces`` alone would triangulate away.
    """
    faces = []
    for line in _iter_lines(path):
        values = line.split()
        if len(values) < 2 or values[0] != 'f':
            continue
        corners = []
        for token in values[1:]:
            parts = token.split('/')
            v = _resolve_index(int(parts[0]), n_vertices)
            t = _resolve_index(int(parts[1]), n_tex) if len(parts) >= 2 and parts[1] else None
            n = _resolve_index(int(parts[2]), n_normals) if len(parts) >= 3 and parts[2] else None
            corners.append(Corner(v, t, n))
        if len(corners) < 3:
            raise ExportError('face with fewer than 3 corners in {}'.format(path))
        faces.append(corners)
    return faces


def corner_token(corner):
    if corner.t is None and corner.n is None:
        return str(corner.v + 1)
    if corner.n is None:
        return '{}/{}'.format(corner.v + 1, corner.t + 1)
    if corner.t is None:
        return '{}//{}'.format(corner.v + 1, corner.n + 1)
    return '{}/{}/{}'.format(corner.v + 1, corner.t + 1, corner.n + 1)


class SourceModel:
    """Original outlines, their attributes, and projected geometry."""

    def __init__(self, path):
        self.path = str(path)
        self.wavefront = Wavefront(self.path, collect_faces=True)
        self.vertices = [tuple(v) for v in self.wavefront.vertices]
        self.tex_coords = [tuple(t) for t in self.wavefront.parser.tex_coords]
        self.normals = [tuple(n) for n in self.wavefront.parser.normals]
        self.faces = read_raw_faces(
            self.path, len(self.vertices), len(self.tex_coords), len(self.normals))
        if not self.faces:
            raise ExportError('no faces found in {}'.format(self.path))
        self.polys2d = [
            project_points([self.vertices[c.v] for c in face]) for face in self.faces]
        self.areas = [signed_area(poly) for poly in self.polys2d]
        # Per-face map from vertex index to projected 2D coordinates.
        self.proj_maps = []
        for face, poly in zip(self.faces, self.polys2d):
            self.proj_maps.append({c.v: p for c, p in zip(face, poly)})


# ---------------------------------------------------------------------------
# Approval and planning
# ---------------------------------------------------------------------------

class SplitApproval(namedtuple('SplitApproval', 'face i j first1 first2')):
    __slots__ = ()


class GroupSpec(namedtuple('GroupSpec', 'name faces rotations splits')):
    __slots__ = ()


class FaceDecision:
    """How one original face is delivered under the chosen rotation."""

    def __init__(self, face_index, kind, emitted, split=None):
        self.face_index = face_index
        self.kind = kind            # 'whole' or 'split'
        self.emitted = emitted      # list of emitted f lines (original corner indices)
        self.split = split

    @property
    def f_count(self):
        return len(self.emitted)


class GroupPlan:
    def __init__(self, name, rotation, decisions):
        self.name = name
        self.rotation = rotation
        self.decisions = decisions

    @property
    def f_count(self):
        return sum(d.f_count for d in self.decisions)


def load_approval(source, model):
    """Parse and validate the approval (dict or path to a JSON file)."""
    if isinstance(source, (str, Path)):
        with open(str(source), 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    else:
        data = source
    groups = []
    seen = {}
    for pos, raw in enumerate(data.get('groups', [])):
        name = raw.get('name', 'group-{}'.format(pos))
        faces = [int(f) for f in raw.get('faces', [])]
        rotations = [int(r) for r in raw.get('rotations', [])]
        if not faces:
            raise ExportError("group '{}' lists no faces".format(name))
        if not rotations or any(r < 0 for r in rotations):
            raise ExportError("group '{}' needs at least one non-negative rotation".format(name))
        for f in faces:
            if not 0 <= f < len(model.faces):
                raise ExportError("group '{}': unknown face {}".format(name, f))
            if f in seen:
                raise ExportError("face {} appears in both '{}' and '{}'".format(f, seen[f], name))
            seen[f] = name
        splits = []
        for raw_split in raw.get('splits', []):
            f = int(raw_split['face'])
            if f not in faces:
                raise ExportError(
                    "group '{}': split references face {} outside the group".format(name, f))
            n = len(model.faces[f])
            i, j = (int(c) for c in raw_split['diagonal'])
            if not (0 <= i < n and 0 <= j < n) or i == j \
                    or (i + 1) % n == j or (j + 1) % n == i:
                raise ExportError(
                    "group '{}': [{}, {}] is not a diagonal of face {}".format(name, i, j, f))
            first = raw_split.get('first')
            first1, first2 = (int(first[0]), int(first[1])) if first else (i, j)
            if first1 not in chain_indices(n, i, j) or first2 not in chain_indices(n, j, i):
                raise ExportError(
                    "group '{}': registered sub-face first corners [{}, {}] do not lie on "
                    'the split chains of face {}'.format(name, first1, first2, f))
            splits.append(SplitApproval(f, i, j, first1, first2))
        groups.append(GroupSpec(name, faces, rotations, splits))
    missing = [f for f in range(len(model.faces)) if f not in seen]
    if missing:
        raise ExportError('faces not covered by any group: {}'.format(missing))
    return groups


def _try_split(model, cache, face_index, split, rotation):
    """Emitted corner sequences for a split face, or None if it does not fit."""
    poly = model.polys2d[face_index]
    n = len(poly)
    if not cache.diagonal_valid(poly, split.i, split.j):
        return None
    emitted = []
    for chain, first in ((chain_indices(n, split.i, split.j), split.first1),
                         (chain_indices(n, split.j, split.i), split.first2)):
        start = (chain.index(first) + rotation) % len(chain)
        if len(chain) > 3:
            sub_poly = [poly[k] for k in chain]
            if not cache.fan_valid(sub_poly, start):
                return None
        emitted.append(rotated(chain, start))
    return emitted


def plan_group(group, model, cache):
    """Pick the group rotation and per-face deliveries.

    Minimizes the delivered f-line count; ties go to the arrangement that
    keeps earlier-registered faces whole, then to the earliest rotation
    listed in the approval. Raises GroupInfeasible with the per-face
    rotation evidence when no rotation satisfies every face.
    """
    splits_by_face = defaultdict(list)
    for split in group.splits:
        splits_by_face[split.face].append(split)

    feasible_rotations = {f: [] for f in group.faces}
    rejected = {f: [] for f in group.faces}
    best = None
    for position, rotation in enumerate(group.rotations):
        decisions = []
        feasible = True
        for f in group.faces:
            n = len(model.faces[f])
            start = rotation % n
            if cache.fan_valid(model.polys2d[f], start):
                decisions.append(FaceDecision(f, 'whole', [rotated(range(n), start)]))
                feasible_rotations[f].append(rotation)
                continue
            chosen = None
            for split in splits_by_face.get(f, []):
                emitted = _try_split(model, cache, f, split, rotation)
                if emitted is not None:
                    chosen = FaceDecision(f, 'split', emitted, split=split)
                    break
            if chosen is None:
                feasible = False
                rejected[f].append({
                    'rotation': rotation,
                    'reason': 'fan from corner {} leaves the outline and no approved '
                              'split fits'.format(start),
                })
            else:
                decisions.append(chosen)
                feasible_rotations[f].append(rotation)
        if not feasible:
            continue
        key = (sum(d.f_count for d in decisions),
               tuple(d.f_count for d in decisions),
               position)
        if best is None or key < best[0]:
            best = (key, rotation, decisions)

    if best is None:
        evidence = []
        for f in group.faces:
            evidence.append({
                'face': f,
                'valid_rotations': feasible_rotations[f],
                'rejected': rejected[f],
            })
        raise GroupInfeasible(group.name, evidence)
    return GroupPlan(group.name, best[1], best[2])


# ---------------------------------------------------------------------------
# Delivery writer
# ---------------------------------------------------------------------------

def _format_float(value):
    return repr(float(value))


def write_delivery(model, plans, out_path):
    """Write the delivery OBJ; returns [(face_index, emitted corners)]."""
    lines = []
    for vertex in model.vertices:
        lines.append('v ' + ' '.join(_format_float(c) for c in vertex))
    for tex in model.tex_coords:
        lines.append('vt ' + ' '.join(_format_float(c) for c in tex))
    for normal in model.normals:
        lines.append('vn ' + ' '.join(_format_float(c) for c in normal))
    out_faces = []
    for plan in plans:
        for decision in plan.decisions:
            for emitted in decision.emitted:
                tokens = [corner_token(model.faces[decision.face_index][k]) for k in emitted]
                lines.append('f ' + ' '.join(tokens))
                out_faces.append((decision.face_index, list(emitted)))
    with open(str(out_path), 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')
    return out_faces


# ---------------------------------------------------------------------------
# Validation against the original outlines
# ---------------------------------------------------------------------------

def _sequences_close(actual, expected, tol=1e-9):
    if len(actual) != len(expected):
        return False
    for a, e in zip(actual, expected):
        if len(a) != len(e):
            return False
        if any(abs(x - y) > tol for x, y in zip(a, e)):
            return False
    return True


def fan_expand(vertex_sequence):
    """Triangle fan exactly as the stock reader's consume_faces does it."""
    triangles = []
    for i in range(2, len(vertex_sequence)):
        if i == 2:
            triangles.append((vertex_sequence[0], vertex_sequence[1], vertex_sequence[2]))
        else:
            triangles.append((vertex_sequence[i], vertex_sequence[0], vertex_sequence[i - 1]))
    return triangles


def validate_delivery(model, plans, out_path):
    """Reopen the delivery with the stock reader and check it geometrically.

    Returns a dict with per-check booleans and a list of problems.
    """
    problems = []
    checks = {}
    delivered = Wavefront(str(out_path), collect_faces=True)

    arrays_ok = (
        _sequences_close(delivered.vertices, model.vertices)
        and _sequences_close(delivered.parser.tex_coords, model.tex_coords)
        and _sequences_close(delivered.parser.normals, model.normals))
    checks['arrays_unchanged'] = arrays_ok
    if not arrays_ok:
        problems.append('delivered v/vt/vn arrays differ from the original (points added '
                        'or attributes changed)')

    expected = [(d.face_index, emitted)
                for plan in plans for d in plan.decisions for emitted in d.emitted]
    delivered_faces = read_raw_faces(
        out_path, len(model.vertices), len(model.tex_coords), len(model.normals))

    corners_ok = True
    if len(delivered_faces) != len(expected):
        corners_ok = False
        problems.append('delivered f-line count {} != planned {}'.format(
            len(delivered_faces), len(expected)))
    else:
        for (face_index, emitted), corners in zip(expected, delivered_faces):
            source = model.faces[face_index]
            planned_vertices = [source[k].v for k in emitted]
            if [c.v for c in corners] != planned_vertices:
                corners_ok = False
                problems.append('face {}: delivered corner sequence does not match the plan'
                                .format(face_index))
                continue
            allowed = set(source)
            for corner in corners:
                if corner not in allowed:
                    corners_ok = False
                    problems.append(
                        'face {}: corner {} alters the signed-off v/vt/vn attributes'
                        .format(face_index, corner_token(corner)))
    checks['corner_attributes'] = corners_ok

    triangles = [tuple(t) for mesh in delivered.mesh_list for t in mesh.faces]
    expected_triangles = []
    triangle_sources = []
    for face_index, emitted in expected:
        vertices = [model.faces[face_index][k].v for k in emitted]
        for tri in fan_expand(vertices):
            expected_triangles.append(tri)
            triangle_sources.append((face_index, emitted, tri))
    sequence_ok = triangles == expected_triangles
    checks['triangle_sequence'] = sequence_ok
    if not sequence_ok:
        problems.append('stock reader triangulation does not align with the planned corners')

    checks['orientation'] = True
    checks['boundary'] = True
    checks['area'] = True
    checks['containment'] = True
    checks['no_overlap'] = True
    if sequence_ok:
        by_face = defaultdict(list)
        for face_index, _, tri in triangle_sources:
            by_face[face_index].append(tri)
        for face_index, face_triangles in by_face.items():
            _validate_face(model, face_index, face_triangles, checks, problems)

    ok = all(checks.values()) and not problems
    return {'ok': ok, 'checks': checks, 'problems': problems}


def _validate_face(model, face_index, triangles, checks, problems):
    poly = model.polys2d[face_index]
    proj = model.proj_maps[face_index]
    area = model.areas[face_index]
    scale = max(1.0, abs(area))
    tol = GEOM_TOL * scale
    orientation = _sign(area)
    source = model.faces[face_index]

    total = 0.0
    edge_balance = defaultdict(int)
    projected = []
    for tri in triangles:
        points = [proj[v] for v in tri]
        projected.append(points)
        tri_area = tri_signed_area(*points)
        if orientation * tri_area <= tol:
            checks['orientation'] = False
            problems.append('face {}: triangle {} loses the oriented order'
                            .format(face_index, tri))
        total += tri_area
        centroid = ((points[0][0] + points[1][0] + points[2][0]) / 3.0,
                    (points[0][1] + points[1][1] + points[2][1]) / 3.0)
        if not point_in_polygon(poly, centroid, tol):
            checks['containment'] = False
            problems.append('face {}: triangle {} reaches outside the original outline'
                            .format(face_index, tri))
        for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
            edge_balance[(a, b)] += 1
            edge_balance[(b, a)] -= 1

    if abs(total - area) > tol * max(4, len(poly)):
        checks['area'] = False
        problems.append('face {}: triangle area sum {} != outline area {}'
                        .format(face_index, total, area))

    expected_boundary = defaultdict(int)
    for k in range(len(source)):
        expected_boundary[(source[k].v, source[(k + 1) % len(source)].v)] += 1
    remaining = {edge: count for edge, count in edge_balance.items() if count > 0}
    if remaining != dict(expected_boundary):
        checks['boundary'] = False
        problems.append('face {}: delivered boundary does not match the original outline'
                        .format(face_index))

    for i in range(len(projected)):
        for j in range(i + 1, len(projected)):
            if triangle_intersection_area(projected[i], projected[j], orientation, tol) > tol:
                checks['no_overlap'] = False
                problems.append('face {}: triangles {} and {} overlap'
                                .format(face_index, triangles[i], triangles[j]))


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def build_report(model, plans, out_faces, validation, input_path, output_path):
    groups = []
    for plan in plans:
        faces = []
        for decision in plan.decisions:
            entry = {
                'face': decision.face_index,
                'decision': decision.kind,
                'out_corners': [list(emitted) for emitted in decision.emitted],
            }
            if decision.split is not None:
                entry['diagonal'] = [decision.split.i, decision.split.j]
            faces.append(entry)
        groups.append({
            'name': plan.name,
            'rotation': plan.rotation,
            'f_lines': plan.f_count,
            'faces': faces,
        })
    trace = []
    for line_no, (face_index, emitted) in enumerate(out_faces, start=1):
        source = model.faces[face_index]
        vertices = [source[k].v for k in emitted]
        corner_of = {v: emitted[k] for k, v in enumerate(vertices)}
        triangles = []
        for tri in fan_expand(vertices):
            triangles.append({
                'source_face': face_index,
                'source_corners': [corner_of[v] for v in tri],
                'vertices': [v + 1 for v in tri],
            })
        trace.append({
            'f_line': line_no,
            'source_face': face_index,
            'source_corners': list(emitted),
            'vertices': [v + 1 for v in vertices],
            'triangles': triangles,
        })
    return {
        'status': 'ok' if validation['ok'] else 'invalid',
        'input': str(input_path),
        'output': str(output_path),
        'stats': {
            'faces_in': len(model.faces),
            'f_lines': len(out_faces),
            'triangles': sum(len(t['triangles']) for t in trace),
        },
        'groups': groups,
        'out_faces': trace,
        'validation': validation,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run(input_path, approval_path, output_path):
    """Plan, emit, and validate a delivery. Returns (report, exit_code)."""
    model = SourceModel(input_path)
    groups = load_approval(approval_path, model)
    cache = GeometryCache()
    plans = []
    infeasible = []
    for group in groups:
        try:
            plans.append(plan_group(group, model, cache))
        except GroupInfeasible as exc:
            infeasible.append({'name': exc.group_name, 'evidence': exc.evidence,
                               'message': str(exc)})
    if infeasible:
        report = {
            'status': 'infeasible',
            'input': str(input_path),
            'groups': infeasible,
        }
        return report, 2
    out_faces = write_delivery(model, plans, output_path)
    validation = validate_delivery(model, plans, output_path)
    report = build_report(model, plans, out_faces, validation, input_path, output_path)
    return report, 0 if validation['ok'] else 3


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='pywavefront.exporter',
        description='Deliver planar OBJ outline batches under approved rotations/splits.')
    parser.add_argument('input', help='source OBJ with the original outlines')
    parser.add_argument('--approval', required=True, help='approval JSON file')
    parser.add_argument('--output', required=True, help='delivery OBJ to write')
    parser.add_argument('--report', help='where to write the JSON report (default: stdout)')
    args = parser.parse_args(argv)

    try:
        report, code = run(args.input, args.approval, args.output)
    except (ExportError, OSError, KeyError, ValueError) as exc:
        print('error: {}'.format(exc), file=sys.stderr)
        return 1

    text = json.dumps(report, indent=2, sort_keys=False)
    if args.report:
        with open(args.report, 'w', encoding='utf-8') as handle:
            handle.write(text + '\n')
    else:
        print(text)
    if code == 2:
        print('no compatible rotation; see report evidence', file=sys.stderr)
    elif code == 3:
        print('delivery failed validation; see report', file=sys.stderr)
    return code


if __name__ == '__main__':
    sys.exit(main())
