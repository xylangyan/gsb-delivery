"""
Pygeobuf's command line interface.

`geobuf encode` and `geobuf decode` read and write to the standard IO
streams.

  $ geobuf encode < foo.json > foo.pbf
  $ geobuf decode < foo.pbf > bar.json

"""


import json
import logging
import sys
import uuid
from decimal import Decimal

import click

import geobuf


logging.basicConfig(stream=sys.stderr, level=logging.INFO)


def print_version(ctx, param, value):
    """Print module version and exit."""
    if not value or ctx.resilient_parsing:
        return
    click.echo(geobuf.__version__)
    ctx.exit()


def _decimal_number(value):
    """Render a Decimal on the coordinate grid as a JSON number."""
    text = format(value, 'f')
    if '.' in text:
        whole, fraction = text.split('.', 1)
        if not fraction.strip('0'):
            return whole
    return text


GEOMETRY_TYPES = frozenset((
    'Point', 'MultiPoint', 'LineString', 'MultiLineString',
    'Polygon', 'MultiPolygon', 'GeometryCollection',
))


def _plain_json_numbers(obj, in_coordinates=False):
    """Keep Decimals inside GeoJSON geometries, restore ordinary numbers.

    Exact mode parses every JSON float as a Decimal. Coordinates need those
    digits, but feature ids, properties and other custom fields must be
    handled exactly as a regular json.load would handle them.
    """
    if isinstance(obj, Decimal):
        return obj if in_coordinates else float(obj)
    if isinstance(obj, dict):
        is_geometry = obj.get('type') in GEOMETRY_TYPES
        plain = {}
        for key, val in obj.items():
            plain[key] = _plain_json_numbers(
                val, in_coordinates or (is_geometry and key == 'coordinates'))
        return plain
    if isinstance(obj, list):
        return [_plain_json_numbers(val, in_coordinates) for val in obj]
    return obj


def _dump_exact(data, sink):
    """json.dump, but emit Decimal coordinates as JSON numbers, not strings."""
    marker = '__geobuf_exact_%s_' % uuid.uuid4().hex
    numbers = []

    def replace(obj):
        if isinstance(obj, Decimal):
            numbers.append(_decimal_number(obj))
            return '%s%d__' % (marker, len(numbers) - 1)
        if isinstance(obj, dict):
            return {key: replace(val) for key, val in obj.items()}
        if isinstance(obj, list):
            return [replace(val) for val in obj]
        return obj

    text = json.dumps(replace(data))
    for index, number in enumerate(numbers):
        text = text.replace('"%s%d__"' % (marker, index), number)
    sink.write(text)


@click.group(help="Pygeobuf command line interface.")
@click.option('--version', is_flag=True, callback=print_version,
              expose_value=False, is_eager=True,
              help="Print Pygeobuf version.")
def cli():
    """Create a context for this command group."""


@cli.command(short_help="Encode a GeoJSON feature collection.")
@click.option('--precision', type=int, default=6,
              help="Decimal encoding precision of coordinates.")
@click.option('--with-z/--without-z', default=False,
              help="Encode Z coordinate values as well as X, Y.")
@click.option('-e', '--exact', '--exact-coordinates', '--exact-coords', 'exact', is_flag=True,
              help="Round the original decimal coordinates half to even and refuse "
                   "coordinates that the geobuf grid cannot carry.")
def encode(precision, with_z, exact):
    """Given GeoJSON on stdin, writes a geobuf file to stdout."""
    logger = logging.getLogger('geobuf')
    stdin = click.get_text_stream('stdin')
    sink = click.get_binary_stream('stdout')
    try:
        data = json.load(stdin, parse_float=Decimal if exact else None)
        if exact:
            data = _plain_json_numbers(data)
        pbf = geobuf.encode(
            data,
            precision if precision >= 0 else 6,
            3 if with_z else 2,
            exact=exact)
        sink.write(pbf)
        sys.exit(0)
    except Exception as exc:
        logger.exception("Failed. Exception caught")
        click.echo("geobuf encode failed: %s" % exc, err=True)
        sys.exit(1)


@cli.command(short_help="Decode a Geobuf byte string.")
@click.option('-e', '--exact', '--exact-coordinates', '--exact-coords', 'exact', is_flag=True,
              help="Preserve every digit of the coordinate grid exactly.")
def decode(exact):
    """Given a Geobuf byte string on stdin, write a GeoJSON feature
    collection to stdout."""
    logger = logging.getLogger('geobuf')
    stdin = click.get_binary_stream('stdin')
    sink = click.get_text_stream('stdout')
    try:
        pbf = stdin.read()
        data = geobuf.decode(pbf, exact=exact)
        if exact:
            _dump_exact(data, sink)
        else:
            json.dump(data, sink)
        sys.exit(0)
    except Exception as exc:
        logger.exception("Failed. Exception caught")
        click.echo("geobuf decode failed: %s" % exc, err=True)
        sys.exit(1)
