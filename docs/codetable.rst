Common code-table reconciliation
================================

The ``rasterstats.codetable`` module solves the *common code table* problem for
code-only land-cover maps whose migration signing table
(迁码签表) leaves a few original codes (原码) mapping to two candidate
categories.

Teams read per-zone original-code histograms with rasterstats' native zonal
intake (cell centers inside the geometry by default; ``all_touched=True`` for
the touched-cell caliber). Masked cells and NoData values are excluded by
``zonal_stats(..., categorical=True)`` itself, so the evidence keeps the same
caliber as ordinary categorical usage. After extraction, each zone contributes
the category counts that have already been signed off (已签计数); only those
``(zone, category)`` pairs are hard constraints.

The solver enumerates every complete code table -- one category per original
code, shared by every zone and map tile -- that reproduces all signed zones
at once. When several tables remain feasible, it answers min/max count
queries for any ``(zone, category)`` and returns the *complete feasible tables*
attaining each end. Endpoints from different candidate tables are never merged
into one receipt (回执).

The worked scenario from the GSB1109 task is implemented as a runnable script
with a small generated raster and three overlapping zones::

    .venv/bin/python examples/reconcile_common_codetable.py

It verifies the center-point and ``all_touched`` calibers by opening the small
raster once per mode, reuses the center-caliber histograms across all stages,
and writes JSON receipts next to the generated fixture. The same numbers are
pinned in ``tests/test_codetable.py``.

Typical usage
-------------

Collect evidence through rasterstats (the original-code histogram) and
reconcile::

    from rasterstats.codetable import collect_code_histograms, reconcile_code_tables

    histograms = collect_code_histograms("zones.geojson", "land_codes.tif")
    candidate_table = {
        1: "grass",        # fixed migration
        2: "water",
        7: ["grass", "water"],   # pending code, two candidates
        8: ["forest", "field"],
    }
    signed_counts = {
        "A": {"grass": 2, "water": 1},
        "B": {"grass": 1, "water": 1},
    }

    result = reconcile_code_tables(histograms, candidate_table, signed_counts)
    result.status          # "unique" | "ambiguous" | "infeasible"
    result.unique_table    # the single common CodeTable when unique

For an unresolved query, the extremes carry their own globally legal witness
tables::

    extremes = result.extremes("A", "forest")
    extremes.minimum, extremes.maximum
    extremes.min_tables    # complete feasible CodeTables attaining the min
    extremes.max_tables    # complete feasible CodeTables attaining the max

Build a JSON-safe receipt (with a built-in consistency self-check) and persist
it::

    receipt = result.to_receipt(
        extreme_queries=[("A", "forest"), ("A", "field")],
        majority_zones=["A"],
    )
    from rasterstats.codetable import validate_receipt, write_receipt
    assert validate_receipt(receipt) == []
    write_receipt(receipt, "codetable_receipt.json")

When the signed zones are mutually contradictory the status is
``"infeasible"`` and ``result.conflicts`` gives per-zone forced mappings plus
the cross-zone code conflict (for example zone A forces code 7 to grass while
zone B forces it to water).

Multiple map tiles covering one zone can be merged before reconciliation with
:func:`rasterstats.codetable.merge_histograms`; the resulting evidence is still
served by one global code table.

API reference
-------------

.. automodule:: rasterstats.codetable
    :members:
    :undoc-members:
    :show-inheritance:
