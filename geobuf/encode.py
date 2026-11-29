# -*- coding: utf-8 -*-

import collections
import json

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Mapping
import six

from . import geobuf_pb2


# sint64 coordinate fields can only carry values in this range.
_INT64_MIN = -(2 ** 63)
_INT64_MAX = 2 ** 63 - 1


class ExactCoordinateError(ValueError):
    """Raised when a coordinate cannot be represented exactly in the geobuf grid."""


def _exact_scaled_decimal(value, precision):
    """Return the decimal value exactly as written, without a float round-trip."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ExactCoordinateError("expected a JSON number, got boolean")
    if isinstance(value, six.integer_types):
        return Decimal(value)
    if isinstance(value, float):
        # Exact rounding needs the literal JSON digits; the CLI supplies
        # Decimal. A bare float has already lost those digits, so refuse it
        # instead of silently collapsing nearby coordinates.
        raise ExactCoordinateError(
            "expected an exact decimal coordinate, got binary float %r" % value)
    if isinstance(value, six.string_types):
        return Decimal(value.strip())
    raise ExactCoordinateError("expected a JSON number, got %s" % type(value).__name__)


def _exact_integer(value, precision):
    """Round the original decimal value to `precision` places, half to even."""
    decimal_value = _exact_scaled_decimal(value, precision)
    quantum = Decimal(1).scaleb(-precision)
    digits = len(decimal_value.as_tuple().digits)
    with localcontext() as ctx:
        ctx.prec = max(digits, precision) + 2
        rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return int(rounded.scaleb(precision))


class Encoder:
    geometry_types = {
        'Point': 0,
        'MultiPoint': 1,
        'LineString': 2,
        'MultiLineString': 3,
        'Polygon': 4,
        'MultiPolygon': 5,
        'GeometryCollection': 6,
    }

    def __init__(self):
        self.json: Mapping = dict()
        self.data: geobuf_pb2.Data = geobuf_pb2.Data()
        self.precision: int = 6
        self.dim: int = 2
        self.e: int = pow(10, self.precision)
        self.exact: bool = False
        self.keys = collections.OrderedDict()

    def encode(self, data_json: Mapping, precision: int = 6, dim: int = 2, exact: bool = False):
        obj = self.json = data_json
        data = self.data = geobuf_pb2.Data()
        data.dimensions = dim
        data.precision = precision

        self.precision = precision
        self.dim = dim
        self.exact = exact
        self.e = pow(10, precision)  # multiplier for converting coordinates into integers

        data_type = obj['type']

        if data_type == 'FeatureCollection':
            self.encode_feature_collection(data.feature_collection, obj)
        elif data_type == 'Feature':
            self.encode_feature(data.feature, obj)
        else:
            self.encode_geometry(data.geometry, obj)

        return data.SerializeToString()

    def encode_feature_collection(self, feature_collection, feature_collection_json):
        self.encode_custom_properties(feature_collection, feature_collection_json, ('type', 'features'))
        for index, feature_json in enumerate(feature_collection_json.get('features')):
            self.encode_feature(feature_collection.features.add(), feature_json,
                                ('feature %d' % index,))

    def encode_feature(self, feature, feature_json, location=('Feature',)):
        self.encode_id(feature, feature_json.get('id'))
        self.encode_properties(feature, feature_json.get('properties'))
        self.encode_custom_properties(feature, feature_json, ('type', 'id', 'properties', 'geometry'))
        self.encode_geometry(feature.geometry, feature_json.get('geometry'), location)

    def encode_geometry(self, geometry, geometry_json, location=()):

        gt = geometry_json['type']
        coords = geometry_json.get('coordinates')
        location = location + (gt,)

        geometry.type = self.geometry_types[gt]

        self.encode_custom_properties(geometry, geometry_json,
                                      ('type', 'id', 'coordinates', 'arcs', 'geometries', 'properties'))

        if gt == 'GeometryCollection':
            for index, geom in enumerate(geometry_json.get('geometries')):
                self.encode_geometry(geometry.geometries.add(), geom,
                                     location + ('geometry %d' % index,))
        elif gt == 'Point':
            self.add_point(geometry.coords, coords, location)
        elif gt == 'MultiPoint':
            self.add_line(geometry.coords, coords, location=location)
        elif gt == 'LineString':
            self.add_line(geometry.coords, coords, location=location)
        elif gt == 'MultiLineString':
            self.add_multi_line(geometry, coords, location=location)
        elif gt == 'Polygon':
            self.add_multi_line(geometry, coords, is_closed=True, location=location)
        elif gt == 'MultiPolygon':
            self.add_multi_polygon(geometry, coords, location)

    def encode_properties(self, obj, props_json):
        if props_json:
            for key, val in props_json.items():
                self.encode_property(key, val, obj.properties, obj.values)

    def encode_custom_properties(self, obj, obj_json, exclude):
        for key, val in obj_json.items():
            if key not in exclude:
                self.encode_property(key, val, obj.custom_properties, obj.values)

    def encode_property(self, key, val, properties, values):
        keys = self.keys

        if key not in keys:
            keys[key] = True
            self.data.keys.append(key)
            key_index = len(self.data.keys) - 1
        else:
            key_index = list(keys.keys()).index(key)

        value = values.add()

        if isinstance(val, dict) or isinstance(val, list):
            value.json_value = json.dumps(val, separators=(',', ':')).encode('utf-8')
        elif isinstance(val, six.text_type):
            value.string_value = val
        elif isinstance(val, float):
            if val.is_integer():
                self.encode_int(int(val), value)
            else:
                value.double_value = val
        elif isinstance(val, bool):
            value.bool_value = val
        elif isinstance(val, six.integer_types):
            self.encode_int(val, value)

        properties.append(key_index)
        properties.append(len(values) - 1)

    @staticmethod
    def encode_int(val, value):
        try:
            if val >= 0:
                value.pos_int_value = val
            else:
                value.neg_int_value = -val
        except ValueError:
            value.double_value = val

    @staticmethod
    def encode_id(obj, id):
        if id is not None:
            if isinstance(id, int):
                obj.int_id = id
            else:
                obj.id = str(id)

    @staticmethod
    def _format_location(location, index, axis, problem):
        parts = list(location)
        parts.append('position %d' % index)
        parts.append('%s axis' % ('xyz'[axis] if axis < 3 else 'axis %d' % (axis + 1)))
        return '%s: %s' % (', '.join(parts), problem)

    def _exact_integer_at(self, coord, index, axis, location):
        try:
            return _exact_integer(coord, self.precision)
        except Exception as exc:
            raise ExactCoordinateError(self._format_location(
                location, index, axis, 'cannot be rounded exactly (%r): %s' % (coord, exc))) from exc

    def add_coord(self, coords, coord, index=0, axis=0, location=()):
        if self.exact:
            coords.append(self._exact_integer_at(coord, index, axis, location))
            return
        coords.append(int(round(coord * self.e)))

    def add_point(self, coords, point, location=()):
        if self.exact:
            for axis, x in enumerate(point):
                n = self._exact_integer_at(x, 0, axis, location)
                if not _INT64_MIN <= n <= _INT64_MAX:
                    raise ExactCoordinateError(self._format_location(
                        location, 0, axis,
                        'value %d is outside the sint64 range representable at '
                        'precision %d' % (n, self.precision)))
                coords.append(n)
            return

        for axis, x in enumerate(point):
            self.add_coord(coords, x, 0, axis, location)

    def add_line(self, coords, points, is_closed=False, location=()):
        sum = [0] * self.dim
        r = range(0, len(points) - int(is_closed))
        if self.exact:
            for i in r:
                for j in range(0, self.dim):
                    absolute = self._exact_integer_at(points[i][j], i, j, location)
                    n = absolute - sum[j]
                    if not _INT64_MIN <= n <= _INT64_MAX:
                        raise ExactCoordinateError(self._format_location(
                            location, i, j,
                            'delta %d from the previous position is outside the sint64 '
                            'range representable at precision %d' % (n, self.precision)))
                    coords.append(n)
                    sum[j] += n
            return

        for i in r:
            for j in range(0, self.dim):
                n = int(round(points[i][j] * self.e) - sum[j])
                coords.append(n)
                sum[j] += n

    def add_multi_line(self, geometry, lines, is_closed=False, location=()):
        if len(lines) != 1:
            for points in lines:
                geometry.lengths.append(len(points) - int(is_closed))

        for course, points in enumerate(lines):
            self.add_line(geometry.coords, points, is_closed,
                          location + ('ring %d' % course,))

    def add_multi_polygon(self, geometry, polygons, location=()):
        if len(polygons) != 1 or len(polygons[0]) != 1:
            geometry.lengths.append(len(polygons))
            for rings in polygons:
                geometry.lengths.append(len(rings))
                for points in rings:
                    geometry.lengths.append(len(points) - 1)

        for polygon_index, rings in enumerate(polygons):
            for ring_index, points in enumerate(rings):
                self.add_line(geometry.coords, points, is_closed=True,
                              location=location + ('polygon %d' % polygon_index,
                                                   'ring %d' % ring_index))
