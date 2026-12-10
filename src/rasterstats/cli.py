import logging

import click
import cligj
import simplejson as json

from rasterstats import gen_point_query, gen_zonal_stats
from rasterstats._version import __version__ as version
from rasterstats.reconcile import reconcile_zones

SETTINGS = dict(help_option_names=["-h", "--help"])


@click.command(context_settings=SETTINGS)
@cligj.features_in_arg
@click.version_option(version=version, message="%(version)s")
@click.option("--raster", "-r", required=True)
@click.option("--all-touched/--no-all-touched", default=False)
@click.option("--band", type=int, default=1)
@click.option("--categorical/--no-categorical", default=False)
@click.option("--indent", type=int, default=None)
@click.option("--info/--no-info", default=False)
@click.option("--nodata", type=int, default=None)
@click.option("--prefix", type=str, default="_")
@click.option("--stats", type=str, default=None)
@click.option("--sequence/--no-sequence", type=bool, default=False)
@cligj.use_rs_opt
def zonalstats(
    features,
    raster,
    all_touched,
    band,
    categorical,
    indent,
    info,
    nodata,
    prefix,
    stats,
    sequence,
    use_rs,
):
    """zonalstats generates summary statistics of geospatial raster datasets
    based on vector features.

    The input arguments to zonalstats should be valid GeoJSON Features. (see cligj)

    The output GeoJSON will be mostly unchanged but have additional properties per
    feature describing the summary statistics (min, max, mean, etc.) of the underlying
    raster dataset.

    The raster is specified by the required -r/--raster argument.

    Example, calculate rainfall stats for each state and output to file:

    \b
       rio zonalstats states.geojson -r rainfall.tif > mean_rainfall_by_state.geojson
    """
    if info:
        logging.basicConfig(level=logging.INFO)

    if stats is not None:
        stats = stats.split(" ")
        if "all" in [x.lower() for x in stats]:
            stats = "ALL"

    zonal_results = gen_zonal_stats(
        features,
        raster,
        all_touched=all_touched,
        band=band,
        categorical=categorical,
        nodata=nodata,
        stats=stats,
        prefix=prefix,
        geojson_out=True,
    )

    if sequence:
        for feature in zonal_results:
            if use_rs:
                click.echo(b"\x1e", nl=False)
            click.echo(json.dumps(feature))
    else:
        click.echo(
            json.dumps({"type": "FeatureCollection", "features": list(zonal_results)})
        )


@click.command(context_settings=SETTINGS)
@cligj.features_in_arg
@click.version_option(version=version, message="%(version)s")
@click.option("--raster", "-r", required=True)
@click.option("--band", type=int, default=1)
@click.option("--nodata", type=int, default=None)
@click.option("--indent", type=int, default=None)
@click.option("--interpolate", type=str, default="bilinear")
@click.option("--property-name", type=str, default="value")
@click.option("--sequence/--no-sequence", type=bool, default=False)
@cligj.use_rs_opt
def pointquery(
    features, raster, band, indent, nodata, interpolate, property_name, sequence, use_rs
):
    """
    Queries the raster values at the points of the input GeoJSON Features.
    The raster values are added to the features properties and output as GeoJSON
    Feature Collection.

    If the Features are Points, the point geometry is used.
    For other Feauture types, all of the vertices of the geometry will be queried.
    For example, you can provide a linestring and get the profile along the line
    if the vertices are spaced properly.

    You can use either bilinear (default) or nearest neighbor interpolation.
    """

    results = gen_point_query(
        features,
        raster,
        band=band,
        nodata=nodata,
        interpolate=interpolate,
        property_name=property_name,
        geojson_out=True,
    )

    if sequence:
        for feature in results:
            if use_rs:
                click.echo(b"\x1e", nl=False)
            click.echo(json.dumps(feature))
    else:
        click.echo(json.dumps({"type": "FeatureCollection", "features": list(results)}))


@click.command(context_settings=SETTINGS)
@cligj.features_in_arg
@click.version_option(version=version, message="%(version)s")
@click.option("--raster", "-r", required=True)
@click.option("--all-touched/--no-all-touched", default=True,
              help="Use the all_touched candidate convention (default: True).")
@click.option("--band", type=int, default=1)
@click.option("--nodata", type=float, default=None)
@click.option("--count-field", default=None, help="Property holding confirmed pixel counts.")
@click.option("--total-field", default=None, help="Property holding signed value totals.")
@click.option("--priority-field", default=None, help="Property holding numeric priority ranks.")
@click.option("--parent-field", default=None, help="Property holding the parent zone id.")
@click.option("--contiguous-field", default=None, help="Property flagging four-edge blocks.")
@click.option("--priority-order", default=None,
              help="Comma-separated zone ids in best-first priority order.")
@click.option("--indent", type=int, default=None)
@click.option("--geojson/--json", default=False,
              help="Emit cell/zone GeoJSON instead of the reconciliation report.")
def reconcile(
    features,
    raster,
    all_touched,
    band,
    nodata,
    count_field,
    total_field,
    priority_field,
    parent_field,
    contiguous_field,
    priority_order,
    indent,
    geojson,
):
    """Reconcile overlapping signed survey zones into one pixel partition.

    Reads zone GeoJSON Features (counts/totals/priority/parent/contiguity may
    live in properties or be supplied through the dedicated options), solves
    the quota-first allocation against ``raster`` using the all_touched
    convention and writes the published reconciliation report (every cell
    destination plus statistics recomputed from the original pixels).

    Example::

        rio reconcile zones.geojson -r cells.tif --priority-order B,A --count-field cleared --total-field signed_sum > result.json
    """
    field_map = {
        count_field: "count",
        total_field: "total",
        priority_field: "priority",
        parent_field: "parent",
        contiguous_field: "contiguous",
    }
    features = list(features)
    for feature in features:
        properties = feature.setdefault("properties", {})
        for source, target in field_map.items():
            if source and source in properties and target not in properties:
                properties[target] = properties[source]

    order = (
        [part.strip() for part in priority_order.split(",") if part.strip()]
        if priority_order
        else None
    )

    result = reconcile_zones(
        raster,
        features,
        band=band,
        nodata=nodata,
        all_touched=all_touched,
        priority_order=order,
    )

    if geojson:
        from rasterstats.reconcile import result_to_geojson

        payload = result_to_geojson(result)
    else:
        payload = result

    click.echo(json.dumps(payload, indent=indent))
