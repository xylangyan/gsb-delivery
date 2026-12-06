.. _inspection-export:

Shift-aware inspection maps
============================

.. versionadded:: 1.3.7 (local feature add-on)

City-inspection teams often draw overlapping authorized rectangles for
different camera distances and shifts.  Exporting those boxes independently
makes two active layers draw the same business device twice.
:mod:`simplekml.inspection` adds an export entry that organizes truly
switchable KML layers from four inputs:

* shifts with half-open ``[begin, end)`` time ranges;
* authorized rectangular source ranges with the half-open area rule
  ``[west, east) x [south, north)``;
* each source's ``Region`` / ``Lod`` pixel visibility range;
* source-layer priority (including revision supersession).

The planner cuts overlapping boxes into disjoint priority-winning product
tiles, gives pixel-threshold high tiles a complementary overview fallback
band, partitions the shift timeline into half-open segments (revision
windows and rollbacks), and emits every business landmark exactly once per
segment.  Each written ``GroundOverlay`` carries ``ExtendedData`` provenance
naming the exact authorized source image it came from.

The generated KML uses only the existing simplekml elements:
:class:`simplekml.Region`, :class:`simplekml.Lod` and
:class:`simplekml.TimeSpan`.  A fresh :class:`simplekml.Kml` is created for
every shift export, so a new shift never inherits the previous shift's camera
or view state.

Main entry points
-----------------

.. autofunction:: simplekml.inspection.export_shift

.. autofunction:: simplekml.inspection.export_all_shifts

.. autofunction:: simplekml.inspection.plan_shift

Readback and local viewport verification
-----------------------------------------

.. autofunction:: simplekml.inspection.read_kml

.. autofunction:: simplekml.inspection.evaluate

The companion sample under ``samples/inspection/`` builds the required
two-neighbor-zone scenario (one district-wide overview, two overlapping east
high-layer revisions with a shrink and rollback, and a day/night shift
change) and reads the written KML back across a fixed viewport set and time
matrix.  Run::

    .venv/bin/python samples/inspection/build_sample.py
    python3 -m pytest tests/test_inspection.py -q

See ``samples/inspection/README.md`` for the full scenario table, the pixel
rig definition and an integration example.

Ordinary single-layer maps are unchanged: ``simplekml.Kml()`` followed by
``kml.newpoint(...)`` / ``kml.newgroundoverlay(...)`` and ``kml.save(...)``
remains the direct export path.
