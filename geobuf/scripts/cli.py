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

import click

import geobuf


logging.basicConfig(stream=sys.stderr, level=logging.INFO)


def print_version(ctx, param, value):
    """Print module version and exit."""
    if not value or ctx.resilient_parsing:
        return
    click.echo(geobuf.__version__)
    ctx.exit()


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
def encode(precision, with_z):
    """Given GeoJSON on stdin, writes a geobuf file to stdout."""
    logger = logging.getLogger('geobuf')
    stdin = click.get_text_stream('stdin')
    sink = click.get_binary_stream('stdout')
    try:
        data = json.load(stdin)
        pbf = geobuf.encode(
            data,
            precision if precision >= 0 else 6,
            3 if with_z else 2)
        sink.write(pbf)
        sys.exit(0)
    except Exception:
        logger.exception("Failed. Exception caught")
        sys.exit(1)


@cli.command(short_help="Decode a Geobuf byte string.")
def decode():
    """Given a Geobuf byte string on stdin, write a GeoJSON feature
    collection to stdout."""
    logger = logging.getLogger('geobuf')
    stdin = click.get_binary_stream('stdin')
    sink = click.get_text_stream('stdout')
    try:
        pbf = stdin.read()
        data = geobuf.decode(pbf)
        json.dump(data, sink)
        sys.exit(0)
    except Exception:
        logger.exception("Failed. Exception caught")
        sys.exit(1)


def parse_indices(value):
    """Parse a comma-separated roster of feature occurrence indexes."""
    if value is None:
        return None
    return [int(part) for part in value.replace(';', ',').split(',') if part.strip()]


def _format_error(error):
    details = []
    if getattr(error, 'source', None):
        details.append("at {}".format(error.source))
    if getattr(error, 'key_index', None) is not None:
        details.append("original key index {}".format(error.key_index))
    if getattr(error, 'value_index', None) is not None:
        details.append("original value index {}".format(error.value_index))
    if getattr(error, 'index', None) is not None:
        details.append("feature occurrence {}".format(error.index))
    if not details:
        return str(error)
    return "{} ({})".format(error, ", ".join(details))


@cli.command(short_help="Keep or remove feature occurrences in a Geobuf file.")
@click.argument('indices', required=False)
@click.option('--keep', help="Comma-separated occurrence indexes to keep.")
@click.option('--drop', help="Comma-separated occurrence indexes to remove.")
@click.option('--no-dedupe', is_flag=True, default=False,
              help="Keep every selected occurrence even when ids repeat.")
def filter(indices, keep, drop, no_dedupe):
    """Read Geobuf on stdin and write the filtered Geobuf to stdout."""
    logger = logging.getLogger('geobuf')
    stdin = click.get_binary_stream('stdin')
    sink = click.get_binary_stream('stdout')
    try:
        keep_values = parse_indices(keep)
        drop_values = parse_indices(drop)
        index_values = parse_indices(indices)
        if keep_values is not None and drop_values is not None:
            raise click.UsageError("--keep and --drop are mutually exclusive")
        if keep_values is None and drop_values is None:
            keep_values = index_values
        elif index_values is not None:
            raise click.UsageError("provide either a roster or --keep/--drop")
        result = geobuf.filter(stdin.read(), keep=keep_values, drop=drop_values,
                               deduplicate=not no_dedupe)
        sink.write(result)
        sys.exit(0)
    except geobuf.FilterError as error:
        click.echo("geobuf filter: {}".format(_format_error(error)), err=True)
        sys.exit(1)
    except click.UsageError as error:
        raise error
    except Exception:
        logger.exception("Failed. Exception caught")
        sys.exit(1)


@cli.command(short_help="List the references in a Geobuf feature collection.")
def inspect():
    """Read Geobuf on stdin and print feature ids, key indexes and references."""
    logger = logging.getLogger('geobuf')
    sink = click.get_text_stream('stdout')
    try:
        data = geobuf.geobuf_pb2.Data()
        data.ParseFromString(click.get_binary_stream('stdin').read())
        if data.WhichOneof('data_type') != 'feature_collection':
            raise ValueError("expected a FeatureCollection")
        collection = data.feature_collection
        for index, feature in enumerate(collection.features):
            id_type = feature.WhichOneof('id_type')
            feature_id = getattr(feature, id_type) if id_type else None
            pairs = list(feature.properties)
            keys = [pairs[i] for i in range(0, len(pairs), 2)]
            custom = list(feature.custom_properties)
            custom_keys = [custom[i] for i in range(0, len(custom), 2)]
            click.echo("{}: id={!r} keys={} custom_keys={}".format(
                index, feature_id, keys, custom_keys), file=sink)
        sys.exit(0)
    except Exception:
        logger.exception("Failed. Exception caught")
        sys.exit(1)
