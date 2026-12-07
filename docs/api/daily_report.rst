Incremental daily-report corrections
=====================================

.. automodule:: adtk.daily_report
   :members:
   :inherited-members:

The ADTK-side entry point next to :class:`adtk.transformer.DoubleRollingAggregate`
is :class:`adtk.transformer.IncrementalDoubleRollingAggregate`, a thin subclass
of :class:`adtk.daily_report.IncrementalDoubleRollingDailyReport` with the
prompt's default parameter shape (center mode, left window ``4min`` with
``closed="left"``, right window 2 rows, ``sum`` on both sides, minimum valid
counts 1 and 2, result right minus left).
