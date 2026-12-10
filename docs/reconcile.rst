Pixel-to-zone reconciliation (街区汇交)
========================================

.. automodule:: rasterstats.reconcile
   :members:
   :undoc-members:

When one measured raster cell is touched by two signed survey zones, ordinary
:func:`rasterstats.zonal_stats` summarises each zone independently and the
same pixel can be counted twice.  :func:`rasterstats.reconcile_zones` turns
the signed clearance counts (and optional value totals, zone-tree
aggregation and four-edge-contiguity locks) into one actual partition of
pixels:

* candidate cells use the caller's ``all_touched`` convention against the
  raster the boundaries are already aligned to;
* nodata / NaN cells are never assigned and cannot pad a zone's count or
  bridge a contiguous block;
* every terminal (leaf) zone receives exactly its confirmed number of valid
  cells; parent zones are recomputed from the same leaf dispatch and never
  claim a second copy;
* signed value totals and ``contiguous=True`` blocks are enforced together
  with the counts;
* among all feasible partitions the solver maximises cells following their
  registered first choice (the highest-priority covering zone, given by
  ``priority_order`` or per-zone ``priority``); ties follow the supplied zone
  order and row-major cell order.

The result is a JSON-friendly dictionary containing every cell's destination
(or ``unassigned`` / ``uncovered`` / ``nodata`` status with a truthful
reason), the canonical ``assignment_map``, per-zone and parent/child reports
recomputed directly from the original pixel values, and structured
``blockers`` when no jointly feasible partition exists.

Basic example
-------------

A one-row raster with values ``2, 9, 4`` and two overlapping zones where
``A`` touches the first two cells and ``B`` touches the last two, with
signed counts ``A=2`` and ``B=1`` and ``B`` holding priority for the shared
middle cell::

    import numpy as np
    from affine import Affine
    from shapely.geometry import box
    from rasterstats import reconcile_zones

    affine = Affine(1, 0, 0, 0, -1, 1)
    zones = [
        {"id": "A", "geometry": box(0, 0, 1.6, 1), "count": 2},
        {"id": "B", "geometry": box(1.4, 0, 3, 1), "count": 1},
    ]
    result = reconcile_zones(
        np.array([[2, 9, 4]]), zones,
        affine=affine, nodata=-999,
        priority_order=["B", "A"],
    )

    result["assignment_map"]
    # {'0,0': 'A', '0,1': 'A', '0,2': 'B'}
    result["zones"]["A"]["sum"]   # 11  (original values 2 + 9)
    result["zones"]["B"]["sum"]   # 4

The count constraint forces the shared middle cell to ``A`` even though its
registered first choice is ``B``.  If that middle cell is nodata, ``ok`` is
``False`` and ``blockers`` name the stuck cell ``(0, 1)`` and the
``count_shortfall`` for ``A``; the missing value is never treated as zero.

Parent/child trees and totals
-----------------------------

Pass ``parent`` on child records (or nested ``children``).  Constraints on a
parent are evaluated over the leaves in its subtree, and the parent report is
aggregated from the same dispatch as its children::

    zones = [
        {"id": "east", "geometry": whole, "count": 2, "total": 8},
        {"id": "east_child", "geometry": whole, "count": 2, "parent": "east"},
        {"id": "west", "geometry": whole, "count": 2, "total": 8},
        {"id": "west_child", "geometry": whole, "count": 2, "parent": "west"},
    ]

Contiguous blocks
-----------------

Set ``"contiguous": True`` on a terminal zone to require its assigned cells
to form one four-edge-connected block in global raster coordinates.  Adjacency
is checked across tile/window boundaries (cells keep their global
``(row, col)`` indices); nodata cells and cells assigned elsewhere never
serve as bridges.

Command line
------------

The same workflow is available as a ``rio`` subcommand (the original
``rio zonalstats`` and ``rio pointquery`` calls are unchanged)::

    rio reconcile zones.geojson -r cells.tif \
        --count-field cleared --total-field signed_sum \
        --priority-order B,A > reconciliation.json

Use ``--geojson`` to publish per-cell destination points plus zone reports as
a GeoJSON FeatureCollection via :func:`result_to_geojson`.

Pure cell table
---------------

When pixel candidates are already known, :func:`reconcile_cells` solves the
same problem from plain cell mappings (``row``, ``col``, ``value``,
``candidates``) without opening a raster.  Thin alias modules
:mod:`rasterstats.allocation` and :mod:`rasterstats.assignment` expose the
same implementation under allocation/assignment-oriented names.
