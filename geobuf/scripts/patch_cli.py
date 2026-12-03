"""
``geobuf patch`` -- local integer-grid modification component.

Subcommands:

  geobuf patch inspect  -- list features, duplicate ids, rings, lengths and
                           raw quantized delta sequences of a package
  geobuf patch apply    -- apply a work-order batch (JSON) to a package and
                           write the reopened-readable package plus receipt
  geobuf patch verify   -- re-open a package and cross-check a receipt

Work-order JSON (a single batch or a list of batches)::

    {
      "batch_id": "PB-20261204-01",
      "version": "archive-20261127",
      "orders": [
        {"order_id": "WO-01", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "delta": [1, 0]},
        {"order_id": "WO-02", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "delta": [1, 0]}
      ]
    }

``feature`` is the 1-based feature occurrence in the FeatureCollection;
``path`` is the geometry sub-path (polygon index inside a MultiPolygon,
including GeometryCollection indices); ``ring`` is the ring index inside the
polygon; ``vertex`` is the 0-based ordinal in the reopened ring, where the
final ordinal (== stored length) is the seam closure alias of the origin.

Changes are integer units of the package's stored quantisation grid.  An
order may give ``delta: [dx, dy]`` or an absolute ``target: [x, y]`` in the
declared archive grid.
"""

import json
import sys

import click

from geobuf.patch import (
    apply_orders,
    inspect_package,
    load_batches,
    verify_receipt,
)


def _read_bytes(path):
    if path == "-":
        return click.get_binary_stream("stdin").read()
    with open(path, "rb") as fh:
        return fh.read()


def _load_json(path):
    if path == "-":
        return json.load(click.get_text_stream("stdin"))
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@click.group(name="patch", help="Apply and verify local integer-grid ring patches.")
def patch():
    """Local Geobuf ring modification tool."""


@patch.command(name="inspect", help="Inspect rings, lengths, quantized coords and duplicate ids.")
@click.argument("package", type=click.Path(exists=True, dir_okay=False))
@click.option("--json-out", type=click.Path(dir_okay=False), default=None,
              help="Write the full inspection JSON to this file.")
def inspect_cmd(package, json_out):
    pbf = _read_bytes(package)
    info = inspect_package(pbf)
    summary = {
        "precision": info["precision"],
        "dimensions": info["dimensions"],
        "feature_count": info["feature_count"],
        "duplicate_ids": info["duplicate_ids"],
        "rings": [{
            "feature_occurrence": r["feature_occurrence"],
            "feature_id": r["feature_id"],
            "geometry_type": r["geometry_type"],
            "geometry_path": r["geometry_path"],
            "ring": r["ring"],
            "stored_length": r["stored_length"],
            "reopened_length": r["reopened_length"],
            "closed": r["closed"],
            "quantized": r["quantized"],
            "raw_deltas": r["raw_deltas"],
        } for r in info["rings"]],
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if json_out:
        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump(info if json_out.endswith(".full.json") else summary,
                      fh, ensure_ascii=False, indent=2)
        click.echo("inspection written to %s" % json_out)
    click.echo(text)


@patch.command(name="apply", help="Apply work orders to a Geobuf package.")
@click.option("--package", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Received previous-version Geobuf package.")
@click.option("--orders", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Work-order batch JSON (single batch, list of batches, or plain order list).")
@click.option("--output", required=True, type=click.Path(dir_okay=False),
              help="Path for the patched, reopen-readable Geobuf package.")
@click.option("--receipt", required=True, type=click.Path(dir_okay=False),
              help="Path for the change receipt JSON (回条; also written on conflicts).")
@click.option("--manifest", type=click.Path(exists=True, dir_okay=False),
              default=None, multiple=True,
              help="Archive manifest JSON for versioned orders (repeatable).")
@click.option("--allow-conflicts", is_flag=True, default=False,
              help="Report-only mode: write the conflict receipt and exit 0.")
def apply_cmd(package, orders, output, receipt, manifest, allow_conflicts):
    pbf = _read_bytes(package)
    batches = load_batches(_load_json(orders))
    manifests = {}
    for path in manifest:
        man = _load_json(path)
        manifests[man["version"]] = man
    result = apply_orders(
        pbf, batches=batches,
        manifests=manifests or None, strict=False,
        input_name=package, output_name=output)

    with open(receipt, "w", encoding="utf-8") as fh:
        json.dump(result.receipt, fh, ensure_ascii=False, indent=2)

    if result.pbf is None:
        click.echo("CONFLICT (%d):\n%s" % (
            len(result.receipt["conflicts"]),
            json.dumps(result.receipt["conflicts"], ensure_ascii=False, indent=2)),
            err=True)
        click.echo("conflict receipt written to %s; no package written." % receipt,
                   err=True)
        if allow_conflicts:
            return
        sys.exit(2)

    with open(output, "wb") as fh:
        fh.write(result.pbf)
    click.echo("patched package: %s (%d bytes)" % (output, len(result.pbf)))
    click.echo("receipt: %s (%d applied change(s), %d alignment(s), %d conflict(s))"
               % (receipt, len(result.receipt["applied_changes"]),
                  len(result.receipt["alias_alignments"]),
                  len(result.receipt["conflicts"])))


@patch.command(name="verify", help="Verify a package against a patch receipt.")
@click.argument("package", type=click.Path(exists=True, dir_okay=False))
@click.argument("receipt_path", type=click.Path(exists=True, dir_okay=False))
def verify_cmd(package, receipt_path):
    pbf = _read_bytes(package)
    receipt = _load_json(receipt_path)
    report = verify_receipt(pbf, receipt)
    click.echo(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"]:
        sys.exit(1)
