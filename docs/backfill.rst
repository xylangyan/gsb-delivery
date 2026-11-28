Previewing byte-level backfills
===============================

Some ingest pipelines keep the original UTF-8 bytes of a field on file and may
only rewrite specific byte ranges, using replacement spellings that a supplier
has signed off on. Each approved spelling carries a review cost, and editors
have confirmed the cleaned text that the whole field should read back as after
ftfy processes it.

.. autofunction:: ftfy.preview_backfill

The result is an ``ftfy.backfill.BackfillPreview``:

.. autoclass:: ftfy.backfill.BackfillPreview

The inputs are described by ``ftfy.backfill.EditableRange`` and
``ftfy.backfill.ReplacementOption`` (plain tuples of the same shape are also
accepted), and ties are reported as ``ftfy.backfill.RangeDisagreement``:

.. autoclass:: ftfy.backfill.EditableRange

.. autoclass:: ftfy.backfill.ReplacementOption

.. autoclass:: ftfy.backfill.RangeDisagreement
