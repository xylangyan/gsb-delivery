# -*- coding: utf-8 -*-
"""Precision selection and verification for re-openable geobuf map sets.

A geobuf ``Data`` message carries a single ``precision``, so one
GeometryCollection (one map) can only use one precision tier. Two failure
modes fight each other when a tier is picked for a map set:

* too coarse: distinct surveyed points quantize to the same grid point and
  merge when the map is reopened (a thin fence collapses into a line);
* too fine: quantized coordinates of legitimate ring-starting points no
  longer fit the native sint64 coordinate field.

This module picks the minimal (most byte-efficient) precision that avoids
both, keeps shared boundary markers decoding to their originally registered
points in every version and every adjacent ring, and verifies the result
with real protobuf round-trips through the stock decoder. When no single
precision fits, the diagnostics distinguish the locations that overflow the
field from the locations where points merge after reopening.

``AtlasVerifier`` verifies a whole atlas and re-verifies it incrementally
when a survey map touching a single shared-boundary group is added: ring
analyses and protobuf round-trips are cached by content hash, so only the
affected group is recomputed.
"""

import hashlib
import json

from .decode import Decoder
from .encode import Encoder, SINT64_MAX, SINT64_MIN

DEFAULT_CANDIDATE_PRECISIONS = tuple(range(0, 16))

KIND_OVERFLOW = 'overflow'
KIND_MERGE = 'merge'
KIND_INEXACT = 'inexact'
KIND_ROUNDTRIP = 'roundtrip'
KIND_WINDING = 'winding'
KIND_MARKER_MISMATCH = 'marker_mismatch'


class Issue(object):
    """A single located problem found at a given precision.

    ``kind`` is one of the ``KIND_*`` constants. ``path`` locates the
    coordinate line inside the GeoJSON document (e.g.
    ``('features', 0, 'geometry', 'ring', 1)``). ``point`` is the offending
    point index, or a ``(first, second)`` pair of indices for a merge.
    ``dim`` is the dimension index for per-dimension issues. ``value`` is
    the offending quantized value (overflow), the collapsed grid point
    (merge), the registered coordinate (inexact) or the conflicting decoded
    values (marker_mismatch).
    """

    __slots__ = ('kind', 'path', 'point', 'dim', 'value')

    def __init__(self, kind, path=(), point=None, dim=None, value=None):
        self.kind = kind
        self.path = tuple(path)
        self.point = point
        self.dim = dim
        self.value = value

    def __eq__(self, other):
        return (isinstance(other, Issue)
                and self.kind == other.kind
                and self.path == other.path
                and self.point == other.point
                and self.dim == other.dim
                and self.value == other.value)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash((self.kind, self.path, self.point, self.dim,
                     repr(self.value)))

    def __repr__(self):
        where = '/'.join(str(p) for p in self.path) or '<root>'
        parts = ['%s at %s' % (self.kind, where)]
        if self.point is not None:
            parts.append('point %s' % (self.point,))
        if self.dim is not None:
            parts.append('dim %d' % self.dim)
        if self.value is not None:
            parts.append('value %r' % (self.value,))
        return '<Issue %s>' % ', '.join(parts)


class Report(object):
    """Issues found in one map at one precision."""

    def __init__(self, precision):
        self.precision = precision
        self.issues = []

    @property
    def ok(self):
        return not self.issues

    def of_kind(self, kind):
        return [i for i in self.issues if i.kind == kind]

    @property
    def overflows(self):
        return self.of_kind(KIND_OVERFLOW)

    @property
    def merges(self):
        return self.of_kind(KIND_MERGE)

    @property
    def inexact(self):
        return self.of_kind(KIND_INEXACT)

    def summary(self):
        parts = []
        for kind, label in ((KIND_OVERFLOW, 'field overflow'),
                            (KIND_MERGE, 'point merge'),
                            (KIND_INEXACT, 'inexact marker'),
                            (KIND_ROUNDTRIP, 'round-trip mismatch'),
                            (KIND_WINDING, 'winding flip'),
                            (KIND_MARKER_MISMATCH, 'marker mismatch')):
            found = self.of_kind(kind)
            if found:
                parts.append('%d %s(s), first: %r'
                                 % (len(found), label, found[0]))
        return '; '.join(parts) if parts else 'clean'

    def __repr__(self):
        return '<Report precision=%d %s>' % (self.precision, self.summary())


class PrecisionConflictError(ValueError):
    """No single candidate precision fits the map. ``reports`` maps each
    candidate precision to its :class:`Report`, distinguishing the locations
    that overflow the native coordinate field from the locations where
    points merge after reopening."""

    def __init__(self, reports):
        self.reports = reports
        lines = ['no single precision fits the map:']
        for precision in sorted(reports):
            lines.append('  precision %d: %s'
                         % (precision, reports[precision].summary()))
        super(PrecisionConflictError, self).__init__('\n'.join(lines))


def iter_geometries(obj, path=()):
    """Yield ``(path, geometry)`` for every geometry in a GeoJSON object."""
    data_type = obj.get('type')
    if data_type == 'FeatureCollection':
        for i, feature in enumerate(obj.get('features') or []):
            for item in iter_geometries(feature, path + ('features', i)):
                yield item
    elif data_type == 'Feature':
        geometry = obj.get('geometry')
        if geometry:
            for item in iter_geometries(geometry, path + ('geometry',)):
                yield item
    elif data_type == 'GeometryCollection':
        for i, geometry in enumerate(obj.get('geometries') or []):
            for item in iter_geometries(geometry, path + ('geometries', i)):
                yield item
    elif data_type in ('Point', 'MultiPoint', 'LineString', 'MultiLineString',
                       'Polygon', 'MultiPolygon'):
        yield path, obj


def iter_lines(data_json):
    """Yield ``(path, points, is_closed, is_point)`` for every coordinate
    line, mirroring how the encoder walks the document."""
    for path, geometry in iter_geometries(data_json):
        data_type = geometry.get('type')
        coords = geometry.get('coordinates')
        if data_type == 'Point':
            yield path, [coords], False, True
        elif data_type in ('MultiPoint', 'LineString'):
            yield path, coords, False, False
        elif data_type == 'MultiLineString':
            for k, line in enumerate(coords):
                yield path + ('line', k), line, False, False
        elif data_type == 'Polygon':
            for k, ring in enumerate(coords):
                yield path + ('ring', k), ring, True, False
        elif data_type == 'MultiPolygon':
            for polygon_index, polygon in enumerate(coords):
                for k, ring in enumerate(polygon):
                    yield path + ('polygon', polygon_index, k), ring, True, False


def quantize(value, precision):
    """Quantize one coordinate exactly like the encoder does."""
    return int(round(value * 10 ** precision))


def _analyze_line(points, is_closed, is_point, precision, dim):
    """Simulate the encoder for one coordinate line and locate overflows
    (stored value does not fit the native sint64 field) and merges
    (distinct input points collapsing to the same grid point)."""
    e = 10 ** precision
    issues = []
    count = len(points) - 1 if is_closed else len(points)
    sums = [0] * dim
    quantized = []
    for i in range(count):
        grid_point = []
        for j in range(dim):
            value = quantize(points[i][j], precision)
            stored = value if is_point else value - sums[j]
            if stored < SINT64_MIN or stored > SINT64_MAX:
                issues.append(Issue(KIND_OVERFLOW, point=i, dim=j,
                                    value=stored))
            sums[j] = value
            grid_point.append(value)
        quantized.append(tuple(grid_point))
    seen = {}
    for i in range(count):
        grid_point = quantized[i]
        first = seen.get(grid_point)
        if first is None:
            seen[grid_point] = i
        elif list(points[i]) != list(points[first]):
            issues.append(Issue(KIND_MERGE, point=(first, i),
                                value=grid_point))
    return issues


def check_markers(markers, precision, dim=2):
    """Locate registered markers that are not exactly representable at
    ``precision`` (reopening would move them off the registered point)."""
    e = 10 ** precision
    issues = []
    for index, marker in enumerate(markers):
        for j in range(min(dim, len(marker))):
            if float(quantize(marker[j], precision)) / e != marker[j]:
                issues.append(Issue(KIND_INEXACT, path=('markers', index),
                                    point=index, dim=j, value=marker[j]))
    return issues


def analyze(data_json, precision, dim=2, markers=None):
    """Return a :class:`Report` locating every field overflow and every
    point merge the map would suffer at ``precision``."""
    report = Report(precision)
    for path, points, is_closed, is_point in iter_lines(data_json):
        for issue in _analyze_line(points, is_closed, is_point,
                                   precision, dim):
            issue.path = path
            report.issues.append(issue)
    if markers:
        report.issues.extend(check_markers(markers, precision, dim))
    return report


def _signed_area(ring):
    area = 0.0
    for i in range(len(ring) - 1):
        area += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return area / 2.0


def _roundtrip_issues(data_json, precision, dim):
    """Encode with real protobuf and decode with the stock decoder, then
    verify quantized values, point order and ring winding survive."""
    encoded = Encoder().encode(data_json, precision, dim)
    decoded = Decoder().decode(encoded)
    e = 10 ** precision
    issues = []
    input_lines = list(iter_lines(data_json))
    decoded_lines = list(iter_lines(decoded))
    if len(input_lines) != len(decoded_lines):
        issues.append(Issue(KIND_ROUNDTRIP,
                            value=('line count %d != %d'
                                   % (len(input_lines), len(decoded_lines)))))
        return issues
    for (path, points, is_closed, _), (_, decoded_points, _, _) \
            in zip(input_lines, decoded_lines):
        count = len(points) - 1 if is_closed else len(points)
        expected = [[float(quantize(points[i][j], precision)) / e
                     for j in range(dim)] for i in range(count)]
        if is_closed:
            expected.append(list(expected[0]))
        got = [list(p[:dim]) for p in decoded_points]
        if got != expected:
            issues.append(Issue(KIND_ROUNDTRIP, path=path))
            continue
        if is_closed:
            area_in = _signed_area(points)
            area_out = _signed_area(decoded_points)
            if area_in and area_out and (area_in < 0) != (area_out < 0):
                issues.append(Issue(KIND_WINDING, path=path))
    return issues


def select_precision(data_json, dim=2, precisions=DEFAULT_CANDIDATE_PRECISIONS,
                     markers=None):
    """Return the minimal (most byte-efficient) precision at which the map
    reopens cleanly: no field overflow, no merged points, all ``markers``
    exactly representable, verified by a real protobuf round-trip through
    the stock decoder. Raises :class:`PrecisionConflictError` when no
    candidate fits."""
    reports = {}
    for precision in precisions:
        report = analyze(data_json, precision, dim=dim, markers=markers)
        if report.ok:
            report.issues.extend(_roundtrip_issues(data_json, precision, dim))
        reports[precision] = report
        if report.ok:
            return precision
    raise PrecisionConflictError(reports)


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'))


def _hash(text):
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def _decode_point(point, precision):
    e = 10 ** precision
    return tuple(float(quantize(c, precision)) / e for c in point)


class _UnionFind(object):
    def __init__(self):
        self.parent = {}

    def find(self, x):
        parent = self.parent
        if x not in parent:
            parent[x] = x
            return x
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(self, a, b):
        self.parent[self.find(a)] = self.find(b)


class _MapResult(object):
    __slots__ = ('precision', 'issues')

    def __init__(self, precision, issues):
        self.precision = precision
        self.issues = issues

    @property
    def ok(self):
        return not self.issues


class VerifyReport(object):
    """Result of an atlas verification run.

    ``issues`` lists every located problem across the atlas (paths are
    prefixed with ``('maps', index)``). ``precisions`` maps map index to the
    selected precision (``None`` where no precision fits). ``stats`` breaks
    down how much work was recomputed versus served from cache.
    """

    def __init__(self):
        self.issues = []
        self.precisions = {}
        self.stats = {}

    @property
    def ok(self):
        return not self.issues

    def __repr__(self):
        return '<VerifyReport ok=%s issues=%d stats=%r>' % (
            self.ok, len(self.issues), self.stats)


class AtlasVerifier(object):
    """Verifies an atlas of GeoJSON maps and re-verifies it incrementally.

    With ``precision='auto'`` each map gets the minimal clean precision
    (subject to ``precisions``); shared boundary markers must decode to
    their registered points in every map that contains them. Ring analyses
    and protobuf round-trips are cached by content hash, so
    :meth:`verify_update` only recomputes the shared-boundary groups the
    added maps actually touch.
    """

    def __init__(self, dim=2, precision='auto',
                 precisions=DEFAULT_CANDIDATE_PRECISIONS):
        self.dim = dim
        self.precision = precision
        self.candidates = tuple(precisions)
        self._reset()

    def _reset(self):
        self._maps = []            # map index -> geojson map
        self._map_keys = []        # map index -> content hash
        self._ring_lines = {}      # ring id -> (points, is_closed, is_point)
        self._ring_paths = {}      # ring id -> path within its map
        self._ring_map = {}        # ring id -> map index
        self._ring_vertices = {}   # ring id -> frozenset of registered points
        self._vertex_rings = {}    # registered point -> set of ring ids
        self._uf = _UnionFind()
        self._groups = {}          # frozenset(ring ids) -> group issues
        self._ring_analysis = {}   # (ring hash, precision) -> issues
        self._roundtrips = {}      # (map key, precision) -> issues
        self._map_results = {}     # (map key, markers key) -> _MapResult
        self._map_current = {}     # map index -> _MapResult

    def verify(self, maps):
        """Fully verify the atlas from scratch (re-selects every map)."""
        self._reset()
        return self._integrate(list(maps))

    def verify_update(self, added_maps):
        """Incrementally verify the atlas after adding survey maps. Only
        shared-boundary groups touched by the added maps are recomputed."""
        return self._integrate(list(added_maps))

    # -- ring level ------------------------------------------------------

    def _ring_issues(self, ring_id, precision):
        points, is_closed, is_point = self._ring_lines[ring_id]
        key = (_hash(_canonical([points, self.dim])), precision)
        issues = self._ring_analysis.get(key)
        if issues is None:
            issues = _analyze_line(points, is_closed, is_point,
                                   precision, self.dim)
            self._ring_analysis[key] = issues
        return issues

    # -- map level -------------------------------------------------------

    def _map_issues_at(self, map_index, precision, markers):
        issues = []
        for ring_id, owner in self._ring_map.items():
            if owner != map_index:
                continue
            for issue in self._ring_issues(ring_id, precision):
                issues.append(Issue(issue.kind,
                                    path=self._ring_paths[ring_id],
                                    point=issue.point, dim=issue.dim,
                                    value=issue.value))
        issues.extend(check_markers(markers, precision, self.dim))
        return issues

    def _roundtrip(self, map_index, precision):
        key = (self._map_keys[map_index], precision)
        issues = self._roundtrips.get(key)
        if issues is None:
            issues = _roundtrip_issues(self._maps[map_index], precision,
                                       self.dim)
            self._roundtrips[key] = issues
        return issues

    def _verify_map(self, map_index, markers):
        map_key = self._map_keys[map_index]
        markers_key = _hash(_canonical(sorted(map(repr, markers))))
        cache_key = (map_key, markers_key)
        result = self._map_results.get(cache_key)
        if result is not None:
            return result, False
        issues = []
        if self.precision == 'auto':
            precision = None
            for candidate in self.candidates:
                candidate_issues = self._map_issues_at(map_index, candidate,
                                                       markers)
                if not candidate_issues:
                    candidate_issues = self._roundtrip(map_index, candidate)
                issues.extend(candidate_issues)
                if not candidate_issues:
                    precision = candidate
                    break
            result = _MapResult(precision, [] if precision is not None
                                else issues)
        else:
            precision = self.precision
            issues = self._map_issues_at(map_index, precision, markers)
            if not issues:
                issues = self._roundtrip(map_index, precision)
            result = _MapResult(precision, issues)
        self._map_results[cache_key] = result
        return result, True

    # -- group level -----------------------------------------------------

    def _check_group(self, members):
        issues = []
        map_indices = set(self._ring_map[ring_id] for ring_id in members)
        for map_index in sorted(map_indices):
            result = self._map_current[map_index]
            for issue in result.issues:
                issues.append(Issue(issue.kind,
                                    path=('maps', map_index) + issue.path,
                                    point=issue.point, dim=issue.dim,
                                    value=issue.value))
        shared = [point for point, rings in self._vertex_rings.items()
                  if len(rings) >= 2 and rings & members]
        for point in shared:
            decoded = set()
            for ring_id in self._vertex_rings[point] & members:
                result = self._map_current[self._ring_map[ring_id]]
                if result.precision is not None:
                    decoded.add(_decode_point(point, result.precision))
            if len(decoded) > 1:
                issues.append(Issue(KIND_MARKER_MISMATCH,
                                    path=('markers', repr(point)),
                                    value=sorted(decoded)))
        return issues

    # -- integration -----------------------------------------------------

    def _integrate(self, added_maps):
        stats = {'maps_total': 0, 'maps_verified': 0, 'maps_reused': 0,
                 'groups_total': 0, 'groups_verified': 0, 'groups_reused': 0}
        new_ring_ids = []
        for map_json in added_maps:
            map_index = len(self._maps)
            self._maps.append(map_json)
            self._map_keys.append(_hash(_canonical(map_json)))
            for path, points, is_closed, is_point in iter_lines(map_json):
                ring_id = (map_index, path)
                self._ring_lines[ring_id] = (points, is_closed, is_point)
                self._ring_paths[ring_id] = path
                self._ring_map[ring_id] = map_index
                vertices = frozenset(tuple(p) for p in points)
                self._ring_vertices[ring_id] = vertices
                self._uf.find(ring_id)
                for vertex in vertices:
                    owners = self._vertex_rings.setdefault(vertex, set())
                    if owners:
                        self._uf.union(ring_id, next(iter(owners)))
                    owners.add(ring_id)
                new_ring_ids.append(ring_id)

        # shared-boundary groups touched by the added maps
        touched_roots = set(self._uf.find(ring_id) for ring_id in new_ring_ids)
        affected_rings = set(ring_id for ring_id in self._ring_map
                             if self._uf.find(ring_id) in touched_roots)
        affected_maps = sorted(set(self._ring_map[ring_id]
                                   for ring_id in affected_rings))

        # drop stale groups overlapping the affected rings
        for group_key in [key for key in self._groups
                          if key & affected_rings]:
            del self._groups[group_key]

        # (re-)verify affected maps with their current shared markers
        for map_index in affected_maps:
            rings = [ring_id for ring_id, owner in self._ring_map.items()
                     if owner == map_index]
            markers = set()
            for ring_id in rings:
                for vertex in self._ring_vertices[ring_id]:
                    if len(self._vertex_rings[vertex]) >= 2:
                        markers.add(vertex)
            result, fresh = self._verify_map(map_index, markers)
            self._map_current[map_index] = result
            stats['maps_verified' if fresh else 'maps_reused'] += 1

        # regroup affected rings and check only those groups
        groups = {}
        for ring_id in affected_rings:
            groups.setdefault(self._uf.find(ring_id), set()).add(ring_id)
        for members in groups.values():
            group_key = frozenset(members)
            cached = self._groups.get(group_key)
            if cached is None:
                self._groups[group_key] = self._check_group(members)
                stats['groups_verified'] += 1
            else:
                stats['groups_reused'] += 1

        report = VerifyReport()
        seen = set()
        for group_key, group_issues in self._groups.items():
            for issue in group_issues:
                if issue not in seen:
                    seen.add(issue)
                    report.issues.append(issue)
        report.precisions = {i: self._map_current[i].precision
                             for i in self._map_current}
        stats['maps_total'] = len(self._maps)
        stats['groups_total'] = len(self._groups)
        report.stats = stats
        return report
