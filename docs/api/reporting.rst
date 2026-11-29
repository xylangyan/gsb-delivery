=============================
Traceable percentile reports
=============================

The :mod:`agate.reporting` subpackage builds daily reports whose percentiles
can be traced back to the original readings, even when the readings are held
in compressed, versioned archives rather than an ordinary :class:`.Table`.

A compressed :class:`~agate.reporting.Segment` records one source, an
inclusive range of original indices, one revision identifier and one constant
reading. Null readings occupy an original index but do not count as valid
readings. Equal values are ordered by source number and then by original
index.

An :class:`~agate.reporting.ArchiveStore` keeps a master and a backup archive
as segments and issues immutable :class:`~agate.reporting.Version` instances:

* A mapping order (:class:`~agate.reporting.MappingEntry`) matches a run of
  backup records to named master indices and revisions. Once it takes effect
  the matched backup records no longer count; only the master records do.
* A correction (:meth:`~agate.reporting.ArchiveStore.issue_correction`)
  replaces the reading and revision at one original index without changing
  the index. If the corrected master index had a backup correspondence, that
  correspondence lapses and the backup record counts independently again;
  other correspondences remain in force.

Each :meth:`~agate.reporting.ArchiveStore.percentile` call returns a
:class:`~agate.reporting.PercentileResult` listing the number of valid
readings, whether a single record or a midpoint was used and the
:class:`~agate.reporting.Origin` (source, original index and revision) of
every record actually used. Reads of raw records, segments and index entries
are counted through :attr:`~agate.reporting.ArchiveStore.reads` against a
budget so that long shifts stay bounded; reset the counter with
:meth:`~agate.reporting.ArchiveStore.reset_reads`.

.. autosummary::
    :nosignatures:

    agate.reporting.ArchiveStore
    agate.reporting.Version
    agate.reporting.Segment
    agate.reporting.MappingEntry
    agate.reporting.Correction
    agate.reporting.Origin
    agate.reporting.PercentileResult
    agate.reporting.DailyReport
    agate.reporting.ReportRegistry
    agate.reporting.Traceability
    agate.reporting.ReadLimitExceeded
    agate.reporting.percentile_report_for_table

.. autoclass:: agate.reporting.ArchiveStore
.. autoclass:: agate.reporting.Version
.. autoclass:: agate.reporting.Segment
.. autoclass:: agate.reporting.MappingEntry
.. autoclass:: agate.reporting.Correction
.. autoclass:: agate.reporting.Origin
.. autoclass:: agate.reporting.PercentileResult
.. autoclass:: agate.reporting.DailyReport
.. autoclass:: agate.reporting.ReportRegistry
.. autoclass:: agate.reporting.Traceability
.. autoclass:: agate.reporting.ReadLimitExceeded
.. autofunction:: agate.reporting.percentile_report_for_table
